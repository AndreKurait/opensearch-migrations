'use strict';

const networkErrors = ['ECONNREFUSED', 'ECONNRESET', 'ETIMEDOUT', 'EAI_AGAIN', 'ENOTFOUND',
      'ENETUNREACH', 'EHOSTUNREACH', 'UND_ERR_CONNECT_TIMEOUT', 'UND_ERR_HEADERS_TIMEOUT',
      'UND_ERR_BODY_TIMEOUT', 'UND_ERR_SOCKET'];

function unavailableOrigin(error) {
  const code = error.cause?.code || error.code;
  if (error.status === 429 || (error.status >= 500 && error.status <= 599)) return `HTTP ${error.status}`;
  if (networkErrors.includes(code)) return code;
  if (error.name === 'TimeoutError') return 'timeout';
}

module.exports = {unavailableOrigin};
