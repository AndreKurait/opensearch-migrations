'use strict';
const {execFile} = require('node:child_process');
const https = require('node:https');
const {isIP} = require('node:net');
const path = require('node:path');
const {Readable} = require('node:stream');
const {promisify} = require('node:util');
const run = promisify(execFile);
const onHostedMac = () => process.platform === 'darwin' && process.env.RUNNER_ENVIRONMENT === 'github-hosted';

// Both the firewall and TLS socket use this DNS answer. The request still verifies the original
// hostname and preserves its HTTPS Host and SNI. Redirects never receive the runtime credential.
async function requestGitHub(url, phase, {method = 'GET', body, headers, signal} = {}) {
  if (url.protocol !== 'https:' || url.port || url.username || url.password) throw new Error('Invalid cache backend');
  const helper = path.resolve(__dirname, '../network/darwin_cache_route.py');
  let stdout;
  try {
    ({stdout} = await run('/usr/bin/python3', ['-I', helper, phase, url.hostname], {timeout: 10_000}));
  } catch (error) {
    const stages = {71: 'CACHE_DNS_FAILED', 72: 'CACHE_ROUTE_FAILED',
      73: 'CACHE_ROUTE_POLICY_REJECTED', 74: 'CACHE_HELPER_OS_FAILED', 75: 'EAI_AGAIN'};
    const code = stages[error.code] ||
      (Number.isInteger(error.code) ? `CACHE_HELPER_EXIT_${error.code}` :
        /^[A-Z][A-Z0-9_]{0,39}$/.test(error.code) ? error.code : 'CACHE_HELPER_FAILED');
    throw Object.assign(new Error('GitHub cache route helper failed'), {code});
  }
  const addresses = stdout.trim().split('\n');
  if (!addresses.length || !addresses.every(ip => isIP(ip))) throw new Error('Invalid GitHub cache resolution');
  for (const [offset, address] of addresses.entries()) {
    try {
      const response = await new Promise((resolve, reject) => {
        const req = https.request(url, {
          agent: false, family: isIP(address), servername: url.hostname, method, headers, signal,
          // TLS must finish constructing the socket before a connect failure can
          // arrive. A synchronous lookup can destroy it before error handlers exist.
          lookup: (name, opts, cb) => process.nextTick(cb, ...(
            name === url.hostname ? [null, address, isIP(address)] : [new Error('Unexpected TLS host')]
          )),
        });
        const timer = setTimeout(() => req.destroy(Object.assign(new Error('Cache connection timed out'), {code: 'ETIMEDOUT'})), 9000);
        req.once('response', res => { clearTimeout(timer); resolve(res); });
        req.once('error', error => { clearTimeout(timer); reject(error); });
        req.end(body);
      });
      return new Response(Readable.toWeb(response), {
        status: response.statusCode,
        headers: response.headers,
      });
    } catch (error) {
      if (offset === addresses.length - 1 || !['ETIMEDOUT','ENETUNREACH','EHOSTUNREACH','ECONNRESET'].includes(error.code)) throw error;
    }
  }
}

module.exports = {onHostedMac, requestGitHub};
