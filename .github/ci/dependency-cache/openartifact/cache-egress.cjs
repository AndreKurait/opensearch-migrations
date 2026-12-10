'use strict';
const http = require('node:http');
const net = require('node:net');

// OpenArtifact's internal network has no default route. Only tunnel TLS to the
// job's results service and the storage accounts used by Actions Cache.
async function cacheEgress(gateway, resultsUrl) {
  const endpoint = new URL(resultsUrl);
  if (endpoint.protocol !== 'https:' || endpoint.port || endpoint.username || endpoint.password ||
      !/^[a-z0-9.-]+\.actions\.githubusercontent\.com$/.test(endpoint.hostname))
    throw new Error('Invalid Actions results endpoint');
  const clients = new Set();
  const server = http.createServer((req, res) => { res.writeHead(403); res.end(); });
  server.on('connection', client => {
    clients.add(client);
    client.once('close', () => clients.delete(client));
  });
  server.on('connect', (req, client, head) => {
    const match = /^([a-z0-9.-]+):443$/.exec(req.url);
    if (!match || (match[1] !== endpoint.hostname && !/^productionresultssa[a-z0-9]*\.blob\.core\.windows\.net$/.test(match[1]))) {
      client.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');
      return;
    }
    const remote = net.connect(443, match[1], () => {
      client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
      if (head.length) remote.write(head);
      client.pipe(remote).pipe(client);
    });
    client.on('error', () => remote.destroy());
    remote.on('error', () => client.destroy());
    client.once('close', () => remote.destroy());
    remote.once('close', () => client.destroy());
  });
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, gateway, resolve); });
  return {url: `http://${gateway}:${server.address().port}`, close() {
    for (const client of clients) client.destroy();
    return new Promise(resolve => server.close(resolve));
  }};
}
module.exports = {cacheEgress};
