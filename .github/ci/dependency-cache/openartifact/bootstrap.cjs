'use strict';
const { execFile } = require('node:child_process');
const fs = require('node:fs/promises');
const path = require('node:path');
const { promisify } = require('node:util');
const images = require('./images.json');
const exec = promisify(execFile);

async function serviceImages(mode) {
  const key = process.env.CI_SERVICE_IMAGE_CACHE_KEY;
  if (!key) {
    if (process.env.GITHUB_ACTIONS === 'true' && process.env.CI_DEPENDENCY_STRICT_READ === '1')
      throw Object.assign(new Error('Strict replay requires the protected service image cache key'),
        {code: 'SERVICE_IMAGE_CACHE_REQUIRED'});
    return;
  }
  const dir = path.join(process.env.RUNNER_TEMP, 'dependency-service-images');
  const archive = path.join(dir, 'images.tar');
  const ids = Object.fromEntries(Object.entries(images).map(([name, pin]) => [name, pin[process.env.RUNNER_ARCH]]));
  if (!Object.values(ids).every(id => /^sha256:[0-9a-f]{64}$/.test(id))) throw new Error('Unsupported service image architecture');
  if (process.env.CI_DEPENDENCY_STRICT_READ === '1') {
    const fallback = path.join(process.env.RUNNER_TEMP, 'dependency-service-artifact', 'images.tar');
    if (await fs.stat(fallback).then(stat => stat.isFile(), error => {
      if (error.code === 'ENOENT') return false;
      throw error;
    })) {
      await exec('docker', ['load', '--input', fallback]);
      for (const id of Object.values(ids)) await exec('docker', ['image', 'inspect', id]);
      return ids;
    }
  }
  const cache = await import('@actions/cache');
  let restored = await cache.restoreCache([dir], key);
  // The toolkit returns undefined for throttled restores as well as absent entries.
  // Strict playback can only obtain these pinned images from the Actions cache.
  for (let attempt = 1; !restored && process.env.CI_DEPENDENCY_STRICT_READ === '1' && attempt < 5; attempt++) {
    await require('node:timers/promises').setTimeout(60_000 + Math.floor(Math.random() * 15_000));
    restored = await cache.restoreCache([dir], key);
  }
  if (restored) {
    await exec('docker', ['load', '--input', archive]);
  } else {
    if (process.env.CI_DEPENDENCY_STRICT_READ === '1') throw Object.assign(new Error(`Missing service image cache ${key}`), {code: 'SERVICE_IMAGE_CACHE_MISS'});
    for (const [name, image] of Object.entries(images)) {
      await exec('docker', ['pull', image.pin]);
      const result = await exec('docker', ['image', 'inspect', '--format', '{{.Id}}', image.pin]);
      if (result.stdout.trim() !== ids[name]) throw new Error(`Unexpected image ID for ${name}`);
    }
    if (mode === 'record') {
      await fs.mkdir(dir, {recursive: true});
      await exec('docker', ['save', '--output', archive, ...Object.values(ids)]);
      await cache.saveCache([dir], key);
    }
  }
  return ids;
}
module.exports = { serviceImages };
