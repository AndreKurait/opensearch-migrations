'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
(async () => {
  const dir = process.env.STATE_startup_dir;
  if (!dir || !path.basename(dir).startsWith('startup-observation-'))
    throw new Error('Missing startup observer state');
  const receipt = JSON.parse(await fs.readFile(path.join(dir, 'check.json'), 'utf8'));
  if (!Number.isSafeInteger(receipt.id)) throw new Error('Invalid observation receipt');
  await fs.writeFile(path.join(dir, 'phase'), 'observer-main');
  await fs.appendFile(process.env.GITHUB_ENV, `STARTUP_PHASE_FILE=${path.join(dir, 'phase')}\n`);
  console.log(`Startup evidence check ${receipt.id} is published.`);
})().catch(error => { console.error(error.message); process.exitCode = 1; });
