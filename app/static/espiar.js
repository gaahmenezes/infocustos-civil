'use strict';
/* Espiar sem sair da tela: parar o mouse (ou o foco do teclado) sobre um código abre um cartão com a descrição, o preço
   do mês, a divisão do custo e o histórico. O clique continua levando à ficha. Só em telas com mouse; bases próprias não. */

const ESP = { cache: new Map(), alvo: null, timer: 0, saida: 0, cartao: null };

function espDados(tipo, base, codigo) {
  const k = `${tipo}|${base}|${codigo}`;
  if (!ESP.cache.has(k)) ESP.cache.set(k, api(`/api/comparativo/item/${tipo}/${base}/${encodeURIComponent(codigo)}`).catch(() => null));
  return ESP.cache.get(k);
}

function espAlvo(a) {
  const m = (a.getAttribute('href') || '').match(/^#\/(composicao|insumo)\/(\w+)\/([^?/]+)(?:\?(.*))?/);
  if (!m || m[2] === 'PROPRIA') return null;
  const q = new URLSearchParams(m[4] || '');
  return { tipo: m[1] === 'composicao' ? 'servico' : 'insumo', base: m[2], codigo: decodeURIComponent(m[3]), ref: q.get('ref') || '' };
}

function espLinha(meses) {
  const pts = meses.filter((x) => x.preco != null);
  if (pts.length < 2) return '';
  const W = 132, H = 30, min = Math.min(...pts.map((x) => x.preco)), max = Math.max(...pts.map((x) => x.preco));
  const y = (v) => (max === min ? H / 2 : H - 3 - ((v - min) / (max - min)) * (H - 6));
  const x = (k) => 3 + (k / (pts.length - 1)) * (W - 6);
  const d = pts.map((p, k) => `${k ? 'L' : 'M'}${x(k).toFixed(1)},${y(p.preco).toFixed(1)}`).join(' ');
  const ult = pts.length - 1;
  return `<svg class="esp-linha" viewBox="0 0 ${W} ${H}" aria-hidden="true"><path d="${d}"/><circle cx="${x(ult).toFixed(1)}" cy="${y(pts[ult].preco).toFixed(1)}" r="2.6"/></svg>`;
}

function espConteudo(alvo, d) {
  if (!d) return '<p class="esp-vazio">Não foi possível carregar este item.</p>';
  const comPreco = d.meses.filter((x) => x.preco != null);
  const doMes = (alvo.ref && d.meses.find((x) => x.referencia === alvo.ref && x.preco != null)) || comPreco[comPreco.length - 1];
  const primeiro = comPreco[0];
  const varia = doMes && primeiro && primeiro !== doMes && primeiro.preco ? doMes.preco / primeiro.preco - 1 : null;
  const dv = d.divisao;
  const partes = dv ? [['mo', 'Mão de obra', '--c-mo'], ['mat', 'Material', '--c-mat'], ['equip', 'Equipamento', '--c-equip'], ['terc', 'Terceiros', '--c-terc']].filter(([k]) => dv[k] > 0.004) : [];
  return `<div class="esp-cab">${codigoBase(d.codigo, d.base)}<span>${alvo.tipo === 'servico' ? 'Composição' : esc(((d.categoria || 'insumo').toLowerCase()).replace(/^./, (x) => x.toUpperCase()))}</span></div>
    <p class="esp-desc">${esc(d.descricao)}</p>
    <div class="esp-preco">${doMes ? `<b>${brl.format(doMes.preco)}</b><span>por ${unid(d.unidade)} · ${esc(doMes.descricao)}</span>` : '<span>Sem preço nos meses carregados</span>'}</div>
    ${partes.length ? `<div class="esp-div" aria-label="${esc(partes.map(([k, n]) => `${n} ${pct.format(dv[k])}`).join(', '))}">${partes.map(([k, , cor]) => `<i style="flex-grow:${dv[k]};background:var(${cor})"></i>`).join('')}</div>
      <p class="esp-leg">${partes.slice(0, 3).map(([k, n, cor]) => `<span style="--cor:var(${cor})">${n} ${pct.format(dv[k])}</span>`).join('')}</p>` : ''}
    ${comPreco.length > 1 ? `<div class="esp-hist">${espLinha(d.meses)}<span>${comPreco.length} meses${varia == null ? '' : Math.abs(varia) < 0.0005 ? ` · sem variação desde ${esc(primeiro.descricao)}` : ` · <b class="${varia > 0 ? 'sobe' : 'desce'}">${varia > 0 ? '+' : ''}${pct.format(varia)}</b> desde ${esc(primeiro.descricao)}`}</span></div>` : ''}
    <p class="esp-dica">Clique para abrir a ficha completa</p>`;
}

function espPosicionar(a) {
  const c = ESP.cartao, r = a.getBoundingClientRect(), cw = c.offsetWidth, ch = c.offsetHeight;
  const vw = document.documentElement.clientWidth, vh = window.innerHeight;
  let left = Math.min(Math.max(8, r.left), vw - cw - 8);
  let top = r.bottom + 8, acima = false;
  if (top + ch > vh - 8 && r.top - ch - 8 > 8) { top = r.top - ch - 8; acima = true; }
  c.style.left = `${left}px`; c.style.top = `${top}px`; c.classList.toggle('acima', acima);
}

async function espAbrir(a) {
  const alvo = espAlvo(a); if (!alvo) return;
  ESP.alvo = a;
  if (!ESP.cartao) {
    ESP.cartao = document.createElement('div'); ESP.cartao.className = 'espiar'; ESP.cartao.setAttribute('role', 'tooltip'); ESP.cartao.id = 'espiar';
    ESP.cartao.addEventListener('pointerenter', () => clearTimeout(ESP.saida));
    ESP.cartao.addEventListener('pointerleave', () => espFechar(160));
    document.body.append(ESP.cartao);
  }
  const c = ESP.cartao;
  c.innerHTML = '<div class="esp-carregando"><i></i><i></i><i></i></div>';
  c.classList.remove('visivel'); c.hidden = false; espPosicionar(a);
  a.setAttribute('aria-describedby', 'espiar');
  requestAnimationFrame(() => c.classList.add('visivel'));
  const d = await espDados(alvo.tipo, alvo.base, alvo.codigo);
  if (ESP.alvo !== a) return;
  c.innerHTML = espConteudo(alvo, d); espPosicionar(a);
}

function espFechar(espera = 0) {
  clearTimeout(ESP.timer); clearTimeout(ESP.saida);
  ESP.saida = setTimeout(() => {
    if (ESP.alvo) ESP.alvo.removeAttribute('aria-describedby');
    ESP.alvo = null;
    if (ESP.cartao) { ESP.cartao.classList.remove('visivel'); ESP.cartao.hidden = true; }
  }, espera);
}

if (window.matchMedia('(hover: hover) and (pointer: fine)').matches) {
  document.addEventListener('pointerover', (e) => {
    const a = e.target.closest && e.target.closest('a.cb-p');
    if (!a || a.closest('.espiar') || a.closest('.ficha-cod')) return;
    if (ESP.alvo === a) { clearTimeout(ESP.saida); return; }
    clearTimeout(ESP.timer); clearTimeout(ESP.saida);
    ESP.timer = setTimeout(() => espAbrir(a), ESP.alvo ? 90 : 420);  // trocando de código com o cartão aberto, abre logo
  });
  document.addEventListener('pointerout', (e) => {
    const a = e.target.closest && e.target.closest('a.cb-p');
    if (!a || (e.relatedTarget && a.contains(e.relatedTarget))) return;
    clearTimeout(ESP.timer);
    if (ESP.alvo) espFechar(200);  // dá tempo de levar o mouse até o cartão
  });
  // teclado: o foco num código também abre (depois de uma pausa), e o Esc fecha
  document.addEventListener('focusin', (e) => {
    const a = e.target.closest && e.target.closest('a.cb-p');
    if (!a || !a.matches(':focus-visible')) return;
    clearTimeout(ESP.timer); ESP.timer = setTimeout(() => espAbrir(a), 600);
  });
  document.addEventListener('focusout', (e) => { if (e.target.closest && e.target.closest('a.cb-p')) espFechar(0); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && ESP.alvo) espFechar(0); });
  document.addEventListener('scroll', () => { if (ESP.alvo) espFechar(0); }, { passive: true, capture: true });
  window.addEventListener('hashchange', () => espFechar(0));
  document.addEventListener('click', (e) => { if (e.target.closest && e.target.closest('a.cb-p')) espFechar(0); });
}
