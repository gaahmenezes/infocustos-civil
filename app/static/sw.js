'use strict';
/* Abertura imediata mesmo com o servidor dormindo (plano gratuito da Render).
   A página e os arquivos da tela vêm da rede quando ela responde rápido (sempre a versão mais nova) e ficam guardados
   neste navegador. Se a rede demora mais de 3 s, a versão guardada aparece na hora e a tela mostra que o servidor está
   acordando; a resposta da rede, quando chega, atualiza o que está guardado. Os dados (/api) nunca são guardados. */

const CACHE = 'infocustos-tela-v1';
const ESPERA = 3000;

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));

function guardar(pedido, resposta) {
  if (resposta && resposta.ok && resposta.type === 'basic' && !resposta.redirected) {
    const copia = resposta.clone();
    caches.open(CACHE).then(async (c) => {
      await c.put(pedido, copia.clone());
      if (pedido === '/') {  // página nova: os arquivos de versões anteriores (?v=...) não servem mais
        const v = ((await copia.text()).match(/\?v=([\w.-]+)"/) || [])[1];
        if (v) for (const k of await c.keys()) { const u = new URL(k.url); if (u.pathname.startsWith('/static/') && u.searchParams.get('v') && u.searchParams.get('v') !== v) c.delete(k); }
      }
    }).catch(() => {});
  }
  return resposta;
}

self.addEventListener('fetch', (e) => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== self.location.origin) return;
  const tela = url.pathname === '/' || url.pathname.startsWith('/static/');
  if (!tela) return;  // dados, entrada, exportações: sempre direto do servidor
  const chave = url.pathname === '/' ? '/' : req;
  e.respondWith((async () => {
    const rede = fetch(req).then((r) => guardar(chave, r));
    const guardada = caches.match(chave);
    const demorou = new Promise((ok) => setTimeout(ok, ESPERA, 'demorou'));
    const primeiro = await Promise.race([rede.catch(() => 'falhou'), demorou]);
    if (primeiro !== 'demorou' && primeiro !== 'falhou') return primeiro;
    const g = await guardada;
    if (g) { e.waitUntil(rede.catch(() => {})); return g; }
    return rede;  // nada guardado ainda (primeira visita): espera a rede
  })());
});
