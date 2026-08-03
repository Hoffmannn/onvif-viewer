const dgram = require('dgram');
const os = require('os');
const { URL } = require('url');
const { parseString } = require('xml2js');
const { Cam } = require('onvif');

const WS_DISCOVERY_PORT = 3702;
const MULTICAST_ADDR = '239.255.255.250';

function guid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function buildProbe(messageId, typesXml) {
  return Buffer.from(
    '<?xml version="1.0" encoding="UTF-8"?>' +
      '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"' +
      ' xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"' +
      ' xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"' +
      ' xmlns:dn="http://www.onvif.org/ver10/network/wsdl"' +
      ' xmlns:tds="http://www.onvif.org/ver10/device/wsdl">' +
      '<e:Header>' +
      `<w:MessageID>uuid:${messageId}</w:MessageID>` +
      '<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>' +
      '<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>' +
      '</e:Header>' +
      '<e:Body>' +
      '<d:Probe>' +
      (typesXml ? `<d:Types>${typesXml}</d:Types>` : '') +
      '</d:Probe>' +
      '</e:Body>' +
      '</e:Envelope>'
  );
}

/** Probes usados por VMS: NVT, Device e probe aberto (sem Types). */
const PROBE_VARIANTS = [
  'dn:NetworkVideoTransmitter',
  'tds:Device',
  'dn:NetworkVideoTransmitter tds:Device',
  '',
];

function localIpv4Interfaces() {
  const result = [];
  const ifaces = os.networkInterfaces();
  for (const [name, addrs] of Object.entries(ifaces)) {
    for (const addr of addrs || []) {
      const family = addr.family === 'IPv4' || addr.family === 4;
      if (!family || addr.internal) continue;
      // Ignora link-local APIPA
      if (addr.address.startsWith('169.254.')) continue;
      const prefix = addr.cidr?.split('/')[1] ? Number(addr.cidr.split('/')[1]) : 24;
      result.push({ name, address: addr.address, netmask: addr.netmask, prefix });
    }
  }
  return result;
}

function subnetHosts(ip, prefix) {
  if (prefix < 24) {
    // Limita varredura a /24 do próprio host para não demorar demais
    prefix = 24;
  }
  const parts = ip.split('.').map(Number);
  const hostBits = 32 - prefix;
  const count = 2 ** hostBits;
  const ipNum = ((parts[0] << 24) | (parts[1] << 16) | (parts[2] << 8) | parts[3]) >>> 0;
  const network = (ipNum & (~((1 << hostBits) - 1) >>> 0)) >>> 0;
  const hosts = [];
  for (let i = 1; i < count - 1; i++) {
    const n = network + i;
    const host = [(n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255].join('.');
    if (host !== ip) hosts.push(host);
  }
  return hosts;
}

function extractText(node) {
  if (node == null) return null;
  if (typeof node === 'string') return node;
  if (typeof node === 'number') return String(node);
  if (Array.isArray(node)) return extractText(node[0]);
  if (typeof node === 'object') {
    if (node._ != null) return String(node._);
    const vals = Object.values(node);
    for (const v of vals) {
      const t = extractText(v);
      if (t) return t;
    }
  }
  return null;
}

function findKey(obj, names) {
  if (!obj || typeof obj !== 'object') return null;
  for (const [k, v] of Object.entries(obj)) {
    const local = k.includes(':') ? k.split(':').pop() : k;
    if (names.includes(local.toLowerCase())) return v;
    const nested = findKey(v, names);
    if (nested) return nested;
  }
  return null;
}

function parseScopes(scopesText) {
  const info = { name: null, manufacturer: null, hardware: null };
  if (!scopesText) return info;
  const parts = String(scopesText).split(/\s+/);
  for (const s of parts) {
    const lower = s.toLowerCase();
    if (lower.includes('/name/')) info.name = decodeURIComponent(s.split('/').pop());
    if (lower.includes('/hardware/')) info.hardware = decodeURIComponent(s.split('/').pop());
    if (lower.includes('/manufacturer/') || lower.includes('/mfr/')) {
      info.manufacturer = decodeURIComponent(s.split('/').pop());
    }
  }
  return info;
}

function parseProbeMatch(xml, rinfoAddress) {
  return new Promise((resolve) => {
    parseString(xml, { explicitArray: false, tagNameProcessors: [] }, (err, result) => {
      if (err || !result) return resolve(null);

      const xaddrsRaw = extractText(findKey(result, ['xaddrs']));
      const scopesRaw = extractText(findKey(result, ['scopes']));
      const urn = extractText(findKey(result, ['address', 'endpointreference']));
      if (!xaddrsRaw) return resolve(null);

      const xaddrs = xaddrsRaw.split(/\s+/).filter(Boolean);
      let chosen = xaddrs.find((u) => {
        try {
          return new URL(u).hostname === rinfoAddress;
        } catch {
          return false;
        }
      }) || xaddrs[0];

      let parsed;
      try {
        parsed = new URL(chosen);
      } catch {
        return resolve(null);
      }

      const scopeInfo = parseScopes(scopesRaw);
      resolve({
        hostname: parsed.hostname,
        port: Number(parsed.port) || (parsed.protocol === 'https:' ? 443 : 80),
        path: parsed.pathname || '/onvif/device_service',
        xaddr: chosen,
        urn: urn || null,
        name: scopeInfo.name || parsed.hostname,
        manufacturer: scopeInfo.manufacturer,
        model: scopeInfo.hardware,
        sourceIp: rinfoAddress,
      });
    });
  });
}

function sendProbes(socket, targetHost) {
  for (const types of PROBE_VARIANTS) {
    const buf = buildProbe(guid(), types);
    socket.send(buf, 0, buf.length, WS_DISCOVERY_PORT, targetHost);
  }
}

/**
 * Descoberta robusta:
 * 1) WS-Discovery multicast em cada interface IPv4
 * 2) Se poucos resultados, scan unicast /24 (como muitos VMS)
 */
async function discoverDevices(options = {}) {
  const timeoutMs = options.timeout || 8000;
  const doUnicast = options.unicast !== false;
  const interfaces = localIpv4Interfaces();
  const found = new Map(); // key = hostname:port

  const addDevice = (device) => {
    if (!device?.hostname) return;
    // Ignora serviços WSD do Windows (não são câmeras ONVIF)
    if (device.port === 5357) return;
    if (!/onvif/i.test(device.path || '') && !/onvif/i.test(device.xaddr || '')) return;
    const key = `${device.hostname}:${device.port}`;
    if (!found.has(key)) found.set(key, device);
  };

  const listenAndProbe = (bindAddress, targets, waitMs) =>
    new Promise((resolve) => {
      const socket = dgram.createSocket({ type: 'udp4', reuseAddr: true });
      let closed = false;

      const close = () => {
        if (closed) return;
        closed = true;
        try {
          socket.close();
        } catch {
          /* ignore */
        }
        resolve();
      };

      socket.on('error', (err) => {
        console.warn(`[discovery] socket ${bindAddress}:`, err.message);
        close();
      });

      socket.on('message', async (msg, rinfo) => {
        const device = await parseProbeMatch(msg.toString(), rinfo.address);
        if (device) addDevice(device);
      });

      socket.bind(0, bindAddress, () => {
        try {
          socket.setBroadcast(true);
        } catch {
          /* ignore */
        }
        try {
          socket.addMembership(MULTICAST_ADDR, bindAddress);
        } catch (err) {
          console.warn(`[discovery] multicast ${bindAddress}:`, err.message);
        }
        try {
          socket.setMulticastInterface(bindAddress);
          socket.setMulticastTTL(16);
        } catch {
          /* ignore */
        }

        // Multicast
        sendProbes(socket, MULTICAST_ADDR);
        // Broadcast local (algumas câmeras respondem)
        try {
          sendProbes(socket, '255.255.255.255');
        } catch {
          /* ignore */
        }

        // Unicast por IP
        for (const host of targets) {
          sendProbes(socket, host);
        }

        setTimeout(close, waitMs);
      });
    });

  // Fase 1: multicast em todas as interfaces
  await Promise.all(
    interfaces.map((iface) => listenAndProbe(iface.address, [], Math.min(timeoutMs, 5000)))
  );

  // Fase 2: unicast na subnet se ainda vazio (ou sempre, se pedido)
  if (doUnicast && found.size === 0 && interfaces.length) {
    console.log('[discovery] Multicast sem resultados — iniciando scan unicast da subnet…');
    await Promise.all(
      interfaces.map(async (iface) => {
        const hosts = subnetHosts(iface.address, iface.prefix);
        // Em lote para não saturar
        const chunkSize = 64;
        for (let i = 0; i < hosts.length; i += chunkSize) {
          const chunk = hosts.slice(i, i + chunkSize);
          await listenAndProbe(iface.address, chunk, 1200);
        }
      })
    );
  } else if (doUnicast && found.size > 0) {
    // Reforço rápido unicast só em torno do que já achou? skip
  }

  return {
    interfaces: interfaces.map((i) => ({ name: i.name, address: i.address, prefix: i.prefix })),
    devices: [...found.values()],
  };
}

/**
 * Tenta conectar sem senha (anônimo), como muitos VMS fazem na descoberta.
 * Se falhar, ainda devolve os dados do probe.
 */
function enrichDevice(device, credentials = {}) {
  return new Promise((resolve) => {
    const cam = new Cam({
      hostname: device.hostname,
      port: device.port,
      path: device.path,
      username: credentials.username || undefined,
      password: credentials.password || undefined,
      timeout: 6000,
    });

    cam.connect((err) => {
      if (err) {
        return resolve({
          ...device,
          connected: false,
          connectError: err.message || String(err),
          authRequired: /not authorized|unauthorized|sender not authorized|401/i.test(
            String(err.message || err)
          ),
        });
      }

      const info = {
        manufacturer: cam.deviceInformation?.manufacturer || device.manufacturer,
        model: cam.deviceInformation?.model || device.model,
        firmwareVersion: cam.deviceInformation?.firmwareVersion || null,
        serialNumber: cam.deviceInformation?.serialNumber || null,
      };

      cam.getStreamUri({ protocol: 'RTSP' }, (streamErr, stream) => {
        const profiles = cam.profiles || [];
        const fetchUri = (profile) =>
          new Promise((res) => {
            if (!profile?.$?.token) return res(null);
            cam.getStreamUri({ protocol: 'RTSP', profileToken: profile.$.token }, (err, s) => {
              res(err ? null : (s?.uri || '').trim() || null);
            });
          });

        Promise.all(profiles.map(fetchUri)).then((uris) => {
          cam.getSnapshotUri({}, (snapErr, snap) => {
            const byName = {};
            profiles.forEach((p, i) => {
              const n = String(p.name || '').toLowerCase();
              if (uris[i]) byName[n] = uris[i];
            });
            const mainUri =
              byName.mainstream ||
              uris.find(Boolean) ||
              (streamErr ? null : stream?.uri) ||
              null;
            const subUri =
              byName.substream ||
              uris.find((u) => u && u !== mainUri && /stream=1/.test(u)) ||
              null;
            const snapshotUri = snapErr ? null : (snap?.uri || '').trim() || null;
            resolve({
              ...device,
              connected: true,
              name: info.model || device.name,
              manufacturer: info.manufacturer,
              model: info.model,
              firmwareVersion: info.firmwareVersion,
              serialNumber: info.serialNumber,
              profiles: profiles.map((p) => ({
                token: p.$?.token,
                name: p.name,
              })),
              streamUri: mainUri,
              subStreamUri: subUri,
              streamError: mainUri ? null : streamErr ? streamErr.message : 'sem stream',
              snapshotUri,
              snapshotError: snapErr ? snapErr.message : null,
            });
          });
        });
      });
    });
  });
}

module.exports = {
  discoverDevices,
  enrichDevice,
  localIpv4Interfaces,
};
