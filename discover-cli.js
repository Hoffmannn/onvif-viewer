/**
 * CLI de descoberta — imprime JSON com streamUri/snapshotUri.
 * Uso: node discover-cli.js
 */
const { discoverDevices, enrichDevice } = require('./discovery');

(async () => {
  const { devices, interfaces } = await discoverDevices({ timeout: 8000, unicast: true });
  const enriched = await Promise.all(devices.map((d) => enrichDevice(d)));
  const payload = {
    ok: true,
    interfaces,
    devices: enriched
      .filter((d) => d.streamUri || d.snapshotUri)
      .map((d) => ({
        hostname: d.hostname,
        port: d.port,
        path: d.path,
        name: d.name,
        model: d.model,
        manufacturer: d.manufacturer,
        streamUri: d.streamUri || null,
        subStreamUri: d.subStreamUri || null,
        snapshotUri: d.snapshotUri || null,
        connected: Boolean(d.connected),
      })),
  };
  process.stdout.write(JSON.stringify(payload));
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err));
  process.exit(1);
});
