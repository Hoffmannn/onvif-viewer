/**
 * CLI PTZ ONVIF — move / stop
 *
 * node ptz-cli.js move --host 192.168.1.26 --port 8899 --path /onvif/device_service --dir up
 * node ptz-cli.js stop --host 192.168.1.26 --port 8899 --path /onvif/device_service
 */
const { Cam } = require('onvif');

function parseArgs(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const key = a.slice(2);
      const next = argv[i + 1];
      if (!next || next.startsWith('--')) {
        out[key] = true;
      } else {
        out[key] = next;
        i++;
      }
    } else {
      out._.push(a);
    }
  }
  return out;
}

function connectCam(opts) {
  return new Promise((resolve, reject) => {
    const cam = new Cam({
      hostname: opts.host,
      port: Number(opts.port) || 80,
      path: opts.path || '/onvif/device_service',
      username: opts.user || undefined,
      password: opts.pass || undefined,
      timeout: 8000,
    });
    cam.connect((err) => (err ? reject(err) : resolve(cam)));
  });
}

function directionVelocity(dir, speed) {
  const s = Math.min(1, Math.max(0.05, Number(speed) || 0.4));
  switch (String(dir).toLowerCase()) {
    case 'up':
      return { x: 0, y: s };
    case 'down':
      return { x: 0, y: -s };
    case 'left':
      return { x: -s, y: 0 };
    case 'right':
      return { x: s, y: 0 };
    default:
      throw new Error(`direção inválida: ${dir}`);
  }
}

async function cmdMove(opts) {
  const cam = await connectCam(opts);
  const velocity = directionVelocity(opts.dir, opts.speed);
  const timeout = Number(opts.timeout) || 450;

  await new Promise((resolve, reject) => {
    cam.continuousMove({ ...velocity, timeout }, (err) => (err ? reject(err) : resolve()));
  });

  process.stdout.write(JSON.stringify({ ok: true, action: 'move', dir: opts.dir, velocity, timeout }));
}

async function cmdStop(opts) {
  const cam = await connectCam(opts);
  await new Promise((resolve, reject) => {
    cam.stop({ panTilt: true, zoom: true }, (err) => (err ? reject(err) : resolve()));
  });
  process.stdout.write(JSON.stringify({ ok: true, action: 'stop' }));
}

(async () => {
  const args = parseArgs(process.argv.slice(2));
  const action = args._[0];
  if (!args.host) {
    throw new Error('--host é obrigatório');
  }
  if (action === 'move') {
    if (!args.dir) throw new Error('--dir é obrigatório (up|down|left|right)');
    await cmdMove(args);
  } else if (action === 'stop') {
    await cmdStop(args);
  } else {
    throw new Error('uso: node ptz-cli.js move|stop --host IP [--port 8899] [--dir up]');
  }
})().catch((err) => {
  process.stderr.write(JSON.stringify({ ok: false, error: err.message || String(err) }));
  process.exit(1);
});
