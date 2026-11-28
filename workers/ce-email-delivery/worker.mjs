const JOBS_PER_TICK = 4;

function orderRequest(env, action, body) {
  return fetch(new URL(`/internal/order-email/${action}`, env.ORDER_SITE_ORIGIN), {
    method: 'POST',
    redirect: 'manual',
    headers: {
      Authorization: `Bearer ${env.ORDER_EMAIL_WORKER_TOKEN}`,
      'Content-Type': 'application/json',
    },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(action === 'claim' ? 45_000 : 12_000),
  });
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
      break;
    }
    const start = await orderRequest(env, 'start', { id, lease });
    if (start.status === 409) continue;
    if (!start.ok) throw new Error('Email outbox lease could not enter sending state');

    const outcome = await deliver(env, token, mime);
    const finish = await orderRequest(env, 'finish', { id, lease, outcome });
    if (!finish.ok) throw new Error('Could not record Graph delivery outcome');
    counts[outcome]++;
    if (outcome === 'retry') break;
  }
  return counts;
}

export default {
  async scheduled(_event, env) {
    console.log('order email outbox poll', await drainOrderEmails(env));
  },
};
