/* Plateforme Sublime Toit : fonctionnement sans réseau.
   - L'appli (page, lecteur de devis PDF, carte intégrée) : réseau d'abord, copie locale si le réseau manque ou traîne.
   - Polices, Leaflet et fonds de carte déjà vus : gardés sur l'appareil.
   - La synchro avec le serveur du bureau, les adresses et les itinéraires ne passent pas par ici :
     les saisies restent sur l'appareil et partent au retour du réseau. */
const VERSION = 'pf-ptest-v2'; // COPIE DE TEST
const COQUILLE = ['./', './index.html', './manifest.webmanifest', './icon-180.png', './icon-192.png', './icon-512.png', './icon-maskable-512.png', './favicon-32.png', './lib/pdfjs/pdf.min.js', './lib/pdfjs/pdf.worker.min.js',
  './carte/', './carte/index.html', './carte/leaflet.js', './carte/leaflet.css', './carte/manifest.webmanifest', './carte/icon-180.png', './carte/icon-512.png'];
const EXTERNES = 'pf-ptest-externes', TUILES = 'pf-ptest-tuiles', MAX_TUILES = 1500;

self.addEventListener('install', e => {
  // Chaque fichier séparément : un fichier manquant ne bloque pas l'installation
  e.waitUntil(caches.open(VERSION).then(c => Promise.allSettled(COQUILLE.map(u => c.add(new Request(u, { cache: 'reload' }))))).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(cles => Promise.all(cles.filter(k => k.startsWith('pf-ptest-') && ![VERSION, EXTERNES, TUILES].includes(k)).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

// Réseau d'abord, mais pas plus de 4 s d'attente quand une copie locale existe
async function reseauDabord(req) {
  const cache = await caches.open(VERSION);
  const url = new URL(req.url);
  const copie = await cache.match(req, { ignoreSearch: true })
    || (req.mode === 'navigate' ? await cache.match(url.pathname.includes('/carte/') ? './carte/index.html' : './index.html') : null);
  const reseau = fetch(req).then(r => { if (r.ok && r.type === 'basic') cache.put(req, r.clone()); return r; });
  if (!copie) return reseau;
  const delai = new Promise(ok => setTimeout(() => ok(null), 4000));
  try { return (await Promise.race([reseau, delai])) || copie; } catch (e) { return copie; }
}
let ajouts = 0;
async function rogner(cache) {
  if (++ajouts % 100) return;
  const cles = await cache.keys();
  for (let i = 0; i < cles.length - MAX_TUILES; i++) await cache.delete(cles[i]);
}
async function cacheDabord(nom, req) {
  const cache = await caches.open(nom);
  const copie = await cache.match(req);
  if (copie) return copie;
  try {
    const r = await fetch(req);
    if (r.ok || r.type === 'opaque') { cache.put(req, r.clone()); if (nom === TUILES) rogner(cache); }
    return r;
  } catch (e) { return Response.error(); }
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin === self.location.origin) return e.respondWith(reseauDabord(req));
  if (url.hostname === 'tile.openstreetmap.org' || (url.hostname === 'data.geopf.fr' && url.pathname.startsWith('/wmts'))) return e.respondWith(cacheDabord(TUILES, req));
  if (/^fonts\.(googleapis|gstatic)\.com$/.test(url.hostname) || url.hostname === 'unpkg.com') return e.respondWith(cacheDabord(EXTERNES, req));
  // Tout le reste (serveur du bureau, adresses, itinéraires…) : réseau uniquement
});
