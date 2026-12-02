const JOBS_PER_TICK = 4;

function orderRequest(env, action, body) {
  const url = new URL(`/internal/order-email/${action}`, env.ORDER_SITE_ORIGIN);
  const request = new Request(url, {
    method: action === 'status' ? 'GET' : 'POST',
    redirect: 'manual',
    headers: {
      Authorization: `Bearer ${env.ORDER_EMAIL_WORKER_TOKEN}`,
      'Content-Type': 'application/json',
    },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(action === 'claim' ? 45_000 : 12_000),
  });
  return env.ORDER_SITE ? env.ORDER_SITE.fetch(request) : fetch(request);
}

async function graphToken(env) {
  const url = `https://login.microsoftonline.com/${encodeURIComponent(env.GRAPH_TENANT_ID)}/oauth2/v2.0/token`;
  const response = await fetch(url, {
    method: 'POST',
    redirect: 'manual',
    body: new URLSearchParams({
      grant_type: 'client_credentials',
      client_id: env.GRAPH_CLIENT_ID,
      client_secret: env.GRAPH_CLIENT_SECRET,
      scope: 'https://graph.microsoft.com/.default',
    }),
    signal: AbortSignal.timeout(12_000),
  });
  if (!response.ok) throw new Error('Graph token request was rejected');
  const { access_token: token } = await response.json();
  if (typeof token !== 'string' || !token) throw new Error('Graph did not return a token');
  return token;
}

async function deliver(env, token, mime) {
  const url = `https://graph.microsoft.com/v1.0/users/${encodeURIComponent(env.GRAPH_SENDER_UPN)}/sendMail`;
  try {
    const response = await fetch(url, {
      method: 'POST',
      redirect: 'manual',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'text/plain' },
      body: mime,
      signal: AbortSignal.timeout(20_000),
    });
    if (response.status === 202) return 'accepted';
    if (response.status === 429) return 'retry';
    if (response.status >= 400 && response.status < 500 && response.status !== 408) return 'failed';
  } catch {
    // Graph may already have accepted a request whose response was lost.
  }
  return 'review';
}

export async function drainOrderEmails(env) {
  const counts = { accepted: 0, retry: 0, failed: 0, review: 0 };
  let token;
  let retryDelay = 0;
  for (let i = 0; i < JOBS_PER_TICK; i++) {
    const claim = await orderRequest(env, 'claim');
    if (claim.status === 204) break;
    if (!claim.ok) throw new Error(`Email outbox claim failed (HTTP ${claim.status})`);
    const { id, lease, mime, sender } = await claim.json();
    if (!Number.isInteger(id) || typeof lease !== 'string' || typeof mime !== 'string' || !mime) {
      throw new Error('Invalid email outbox response');
    }
    try {
      if (typeof sender !== 'string' || sender.toLowerCase() !== env.GRAPH_SENDER_UPN?.toLowerCase()) {
        throw new Error('Worker sender differs from order email sender');
      }
      token ??= await graphToken(env);
    } catch {
      const result = await orderRequest(env, 'finish', { id, lease, outcome: 'retry', before_send: true });
      if (!result.ok) throw new Error('Could not record pre-send email retry');
      counts.retry++;
      retryDelay = Number(result.headers.get('X-Order-Email-Retry-Seconds'));
      break;
    }
    const start = await orderRequest(env, 'start', { id, lease });
    if (start.status === 409) continue;
    if (!start.ok) throw new Error('Email outbox lease could not enter sending state');

    const outcome = await deliver(env, token, mime);
    const finish = await orderRequest(env, 'finish', { id, lease, outcome });
    if (!finish.ok) throw new Error('Could not record Graph delivery outcome');
    counts[outcome]++;
    if (outcome === 'retry') {
      retryDelay = Number(finish.headers.get('X-Order-Email-Retry-Seconds'));
      break;
    }
  }
  if (retryDelay > 0) {
    await env.ORDER_EMAIL_QUEUE.send({ wake: true }, { delaySeconds: retryDelay + 1 });
  }
  return counts;
}

async function validWakeToken(request, env) {
  const received = request.headers.get('Authorization');
  if (!env.ORDER_EMAIL_WAKE_TOKEN || !received?.startsWith('Bearer ')) return false;
  const encoder = new TextEncoder();
  const [left, right] = await Promise.all([
    crypto.subtle.digest('SHA-256', encoder.encode(received.slice(7))),
    crypto.subtle.digest('SHA-256', encoder.encode(env.ORDER_EMAIL_WAKE_TOKEN)),
  ]);
  return crypto.subtle.timingSafeEqual(left, right);
}

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    const health = request.method === 'GET' && path === '/callback-health';
    const wake = request.method === 'POST' && path === '/wake';
    if ((!health && !wake) || !await validWakeToken(request, env)) return new Response(null, { status: 404 });
    if (health) {
      const response = await orderRequest(env, 'status');
      const enabled = response.ok && (await response.json()).enabled === true;
      return new Response(null, { status: enabled ? 204 : 502, headers: { 'Cache-Control': 'no-store' } });
    }
    await env.ORDER_EMAIL_QUEUE.send({ wake: true });
    return new Response(null, { status: 202 });
  },

  async queue(_batch, env) {
    console.log('order email queue wake', await drainOrderEmails(env));
  },

  async scheduled(_event, env) {
    console.log('order email outbox poll', await drainOrderEmails(env));
  },
};
