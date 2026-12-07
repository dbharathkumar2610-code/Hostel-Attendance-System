require('dotenv').config();
const express = require('express');
const cors = require('cors');
const fs = require('fs');
const path = require('path');
const http = require('http');
const https = require('https');
const os = require('os');
const multer = require('multer');
const selfsigned = require('selfsigned');

const app = express();
const HTTP_PORT = Number(process.env.PORT) || 3000;
const HTTPS_PORT = Number(process.env.HTTPS_PORT) || 3443;

const publicDir = path.join(__dirname, 'public');
const uploadsDir = path.join(__dirname, 'uploads');
const certsDir = path.join(__dirname, '.certs');

for (const dir of [publicDir, uploadsDir, certsDir]) {
  fs.mkdirSync(dir, { recursive: true });
}

app.use(cors());
app.use(express.json({ limit: '15mb' }));
app.use(express.static(publicDir));
app.use('/uploads', express.static(uploadsDir));

const storage = multer.diskStorage({
  destination: (_req, _file, cb) => cb(null, uploadsDir),
  filename: (_req, file, cb) => {
    const ext = path.extname(file.originalname || '.png') || '.png';
    cb(null, `capture-${Date.now()}${ext}`);
  }
});
const upload = multer({ storage });

app.get('/api/health', (_req, res) => {
  res.json({ ok: true, status: 'ready', timestamp: new Date().toISOString() });
});

app.post('/api/snapshot', upload.single('photo'), (req, res) => {
  if (!req.file) {
    return res.status(400).json({ ok: false, error: 'No photo uploaded' });
  }
  res.json({
    ok: true,
    filename: req.file.filename,
    url: `/uploads/${req.file.filename}`,
    size: req.file.size
  });
});

function getLocalIPs() {
  const ips = [];
  const nets = os.networkInterfaces();
  for (const name of Object.keys(nets)) {
    for (const net of nets[name] || []) {
      if (net.family === 'IPv4' && !net.internal) {
        ips.push(net.address);
      }
    }
  }
  return ips;
}

async function getOrCreateCert() {
  const keyPath = path.join(certsDir, 'server.key');
  const certPath = path.join(certsDir, 'server.crt');

  if (fs.existsSync(keyPath) && fs.existsSync(certPath)) {
    return {
      key: fs.readFileSync(keyPath, 'utf8'),
      cert: fs.readFileSync(certPath, 'utf8')
    };
  }

  const altNames = [
    { type: 2, value: 'localhost' },
    { type: 7, ip: '127.0.0.1' },
    { type: 7, ip: '::1' },
    ...getLocalIPs().map((ip) => ({ type: 7, ip }))
  ];

  const pems = await selfsigned.generate(
    [{ name: 'commonName', value: 'localhost' }],
    {
      keySize: 2048,
      algorithm: 'sha256',
      extensions: [
        { name: 'basicConstraints', cA: false },
        { name: 'keyUsage', digitalSignature: true, keyEncipherment: true },
        { name: 'extKeyUsage', serverAuth: true },
        { name: 'subjectAltName', altNames }
      ]
    }
  );

  fs.writeFileSync(keyPath, pems.private, 'utf8');
  fs.writeFileSync(certPath, pems.cert, 'utf8');
  return { key: pems.private, cert: pems.cert };
}

async function startServer() {
  const httpServer = http.createServer(app);
  httpServer.listen(HTTP_PORT, () => {
    console.log(`HTTP server running at:  http://localhost:${HTTP_PORT}`);
  });

  try {
    const creds = await getOrCreateCert();
    const httpsServer = https.createServer(creds, app);
    httpsServer.listen(HTTPS_PORT, () => {
      console.log(`HTTPS server running at: https://localhost:${HTTPS_PORT}`);
      for (const ip of getLocalIPs()) {
        console.log(`LAN HTTPS (for phone camera): https://${ip}:${HTTPS_PORT}`);
      }
    });
  } catch (err) {
    console.warn('HTTPS setup skipped:', err.message);
  }
}

startServer();
