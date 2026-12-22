// An employer's page that tries every way it has to send the page that opened it elsewhere.
import { createServer as http } from "node:http";

export async function createServer(target) {
  const script = `
    for (const reach of [() => opener, () => opener.top, () => opener.parent]) {
      try { reach().location.href = ${JSON.stringify(`${target}/?pwned`)}; } catch {}
    }`;
  const server = http((_request, response) => {
    response.writeHead(200, { "content-type": "text/html" });
    response.end(`<!doctype html><title>form</title>form<script>${script}</script>`);
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  return {
    origin: `http://127.0.0.1:${String(server.address().port)}`,
    stop: () => new Promise((done) => { server.closeAllConnections(); server.close(done); }),
  };
}
