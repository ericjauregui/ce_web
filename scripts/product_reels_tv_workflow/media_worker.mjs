const manifest = 'website_reels/manifests/website.json';
const videoPath = /^website_reels\/[a-z0-9_-]+\.mp4$/i;
const posterPath = /^website_reels\/posters\/[a-z0-9_-]+\.(?:jpg|webp)$/i;

const catalogPath = /^catalog_images\/[0-9a-f]{16}\/[a-z0-9_.-]+\.(?:jpg|webp)$/i;
const siteImagePath = /^site_images\/[0-9a-f]{16}\/[a-z0-9_.-]+\.(?:png|jpg|webp)$/i;
const siteWidths = new Set(['640', '768', '960', '1200', '1440', '1920']);
const widths = new Set(['80', '160', '320', '480', '640', '960', '1200']);

async function optimized(request, env, ctx, key, url) {
  const width = url.searchParams.get('width');
  const siteImage = siteImagePath.test(key);
  if (!(siteImage ? siteWidths : widths).has(width) || url.searchParams.size !== 1) {
    return new Response(null, { status: 400 });
  }
  const cacheKey = new Request(url.origin + url.pathname + '?width=' + width);
  let response = await caches.default.match(cacheKey);
  if (!response) {
    const object = await env.REELS_BUCKET.get(key);
    if (!object) return new Response(null, { status: 404 });
    const result = await env.IMAGES.input(object.body)
      .transform({ width: Number(width), fit: 'scale-down' })
      .output({ format: 'image/webp', quality: siteImage ? 78 : 85 });
    const rendered = result.response();
    if (!rendered.ok) return rendered;
    const headers = new Headers(rendered.headers);
    headers.set('Cache-Control', 'public, max-age=31536000, immutable');
    headers.set('Access-Control-Allow-Origin', '*');
    response = new Response(rendered.body, { headers });
    ctx.waitUntil(caches.default.put(cacheKey, response.clone()));
  }
  return request.method === 'HEAD' ? new Response(null, { headers: response.headers }) : response;
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response(null, { status: 405, headers: { Allow: 'GET, HEAD' } });
    }

    const url = new URL(request.url);
    const key = url.pathname.slice(1);
    const isVideo = videoPath.test(key);
    const isPoster = posterPath.test(key);
    if (siteImagePath.test(key) || catalogPath.test(key) || (isPoster && url.searchParams.has('width'))) {
      return optimized(request, env, ctx, key, url);
    }
    if (key !== manifest && !isVideo && !isPoster) {
      return new Response(null, { status: 404 });
    }

    const headers = new Headers({
      'Content-Type': isVideo ? 'video/mp4' : isPoster ? (key.endsWith('.webp') ? 'image/webp' : 'image/jpeg') : 'application/json',
      'Cache-Control': key === manifest ? 'public, max-age=60' : 'public, max-age=3600',
      'Accept-Ranges': 'bytes',
      'Access-Control-Allow-Origin': '*',
    });
    const requestedRange = request.headers.get('Range');
    if (request.method === 'HEAD' || !requestedRange) {
      const object = request.method === 'HEAD'
        ? await env.REELS_BUCKET.head(key)
        : await env.REELS_BUCKET.get(key);
      if (!object) return new Response(null, { status: 404 });
      headers.set('Content-Length', object.size);
      headers.set('ETag', object.httpEtag);
      return new Response(object.body ?? null, { headers });
    }

    const info = await env.REELS_BUCKET.head(key);
    if (!info) return new Response(null, { status: 404 });
    const range = /^bytes=(\d*)-(\d*)$/.exec(requestedRange);
    let start = 0;
    let end = info.size - 1;
    if (range?.[1]) {
      start = Number(range[1]);
      if (range[2]) end = Math.min(end, Number(range[2]));
    } else if (range?.[2]) {
      start = Math.max(0, info.size - Number(range[2]));
    } else {
      start = info.size;
    }
    if (start > end) {
      headers.set('Content-Range', `bytes */${info.size}`);
      return new Response(null, { status: 416, headers });
    }
    const length = end - start + 1;
    const object = await env.REELS_BUCKET.get(key, {
      range: { offset: start, length },
      onlyIf: { etagMatches: info.etag },
    });
    if (!object?.body) return new Response(null, { status: 503 });
    headers.set('ETag', object.httpEtag);
    headers.set('Content-Length', length);
    headers.set('Content-Range', `bytes ${start}-${end}/${info.size}`);
    return new Response(object.body, { status: 206, headers });
  },
};
