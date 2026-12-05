import signedVideo from "./index.js";

const origin = "https://dev.xn--oj4bo6fugp3an0c.com";
const mount = "/media";

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const scope = /^\/media(\/tenants\/12\/video\/hls\/[1-9]\d*\/)[\w./-]+$/.exec(url.pathname);
    if (url.origin !== origin || !scope) return new Response(null, { status: 404 });
    if (request.method !== "GET" && request.method !== "HEAD") return new Response(null, { status: 405 });
    url.pathname = url.pathname.slice(mount.length);
    const upstream = await signedVideo.fetch(new Request(url, { headers: request.headers }), env, ctx);
    if (request.method === "HEAD") {
      await upstream.body?.cancel();
      return new Response(null, { status: upstream.status, headers: upstream.headers });
    }
    if (!upstream.ok || !url.pathname.endsWith(".m3u8")) return upstream;

    // resolve the signed child paths in the same tenant and video as the admitted playlist.
    const lines = (await upstream.text()).split("\n");
    for (let i = 0; i < lines.length; i++) {
      const child = lines[i].trim();
      if (!child || child.startsWith("#")) continue;
      const target = new URL(child, url);
      if (target.origin !== origin || !target.pathname.startsWith(scope[1]) || !target.searchParams.has("sig")) {
        return new Response(null, { status: 502 });
      }
      lines[i] = mount + target.pathname + target.search;
    }
    const headers = new Headers(upstream.headers);
    headers.delete("Content-Length");
    return new Response(lines.join("\n"), { headers });
  },
};
