'use strict';
/* Mão de obra do orçamento: horas do profissional que define cada serviço (das composições), por etapa e por unidade.
   Sem prazo estimado nem cronograma: na obra, vários serviços correm ao mesmo tempo. */

const PRZ = { dados: null, id: null, abertas: new Set(), servicos: false };
const horasFmt = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 1, minimumFractionDigits: 1 });

function przConfig(id) {
  let c = {};
  try { c = JSON.parse(localStorage.getItem(`infocustos-prazo-${id}`) || '{}') || {}; } catch (_) { c = {}; }
  return { jornada: 8, prod: 100, modo: 'equipe', alvo: '', equipe: {}, paralelas: [], inicio: '', ...c };
}
function przGravar(id, c) { try { localStorage.setItem(`infocustos-prazo-${id}`, JSON.stringify(c)); } catch (_) { /* só nesta visita */ } }

async function przDados(o) {
  if (PRZ.id !== o.id || !PRZ.dados || PRZ.versao !== o.atualizado_em) {
    PRZ.dados = await req(`/api/orcamentos/${o.id}/mao-de-obra`); PRZ.id = o.id; PRZ.versao = o.atualizado_em;
  }
  return PRZ.dados;
}

const przSoma = (h) => Object.values(h).reduce((s, v) => s + v, 0);
// horas por unidade do serviço (h/m², h/un...): só o profissional que define o prazo, com a produtividade informada
const huFmt = new Intl.NumberFormat('pt-BR', { minimumFractionDigits: 2, maximumFractionDigits: 4 });
function przHu(i, cfg) {
  const h = przSoma(i.horas_prazo || {}), q = Number(i.quantidade) || 0;
  if (!i.principal || !q) return '—';
  return `${huFmt.format(h / q / ((Number(cfg.prod) || 100) / 100))} h/${unid(i.unidade)}`;
}
// quem define o prazo do serviço (só as horas dele contam) e, à parte, quem acompanha (não soma no prazo)
function przQuem(i, nomes, lim = 3) {
  const outros = Object.entries(i.horas).filter(([k]) => k !== i.principal).sort((a, b) => b[1] - a[1]);
  const txt = outros.slice(0, lim).map(([k, v]) => `${esc(nomes[k] || k)} ${horasFmt.format(v)} h`).join(', ') + (outros.length > lim ? ` e mais ${outros.length - lim}` : '');
  return `<b>${esc(nomes[i.principal] || i.principal)} ${horasFmt.format(i.horas[i.principal])} h</b> define o prazo${outros.length ? ` · acompanham, sem somar: ${txt}` : ''}`;
}
const przExcel = (o, cfg) => `/api/orcamentos/${o.id}/mao-de-obra.xlsx?${new URLSearchParams({ produtividade: cfg.prod })}`;
// quem mais tem horas numa etapa (com o que está dentro), entre os que definem as horas de cada serviço
const przQuemEtapa = (e) => Object.entries(e.horas_prazo || {}).sort((a, b) => b[1] - a[1]).map(([k]) => k)[0] || null;

// ---------- produtividade por serviço: equipe e prazo de cada serviço, com todos os profissionais da composição ----------
const prodFmt = new Intl.NumberFormat('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 2 });
const diaFmt = new Intl.NumberFormat('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
// índice da composição (h/un) de um profissional: editável; editado, mostra o da composição e o botão de salvar nela
function przIndice(i, k, nomes) {
  const base = (i.indice_base || {})[k]; if (!(base > 0)) return '';
  const ed = (i.indice || {})[k]; const un = esc(unid(i.unidade)); const nome = esc(nomes[k] || k);
  return `<span class="prz-ind${ed ? ' prz-ind-ed' : ''}"><input class="prz-in prz-ind-in" inputmode="decimal" data-prz-item="${i.id}" data-campo="indice" data-prof-ind="${esc(k)}"
      value="${huFmt.format(ed || base)}" aria-label="${nome}: índice em horas por ${un} no item ${esc(i.numero)}"> h/${un}
    ${ed ? `<small>composição: ${huFmt.format(base)} · <button type="button" class="link-acao" data-ind-voltar="${esc(k)}" data-prz-item="${i.id}">voltar</button></small>
      ${i.salva_na_composicao ? `<button type="button" class="botao botao-p" data-ind-salvar="${esc(k)}" data-prz-item="${i.id}">Salvar na composição</button>`
        : '<small>Composição oficial: o índice vale só neste orçamento.</small>'}` : ''}</span>`;
}
const NOME_TIPO = { vertical: 'Vertical', loteamento: 'Loteamento', horizontal: 'Horizontal' };
// produtividade de um serviço (a mesma conta do servidor), em um de dois modos:
// pelo prazo: equipe de cada profissional = horas ÷ (prazo × jornada), arredondado para cima;
// equipe informada: cada profissional leva horas ÷ (pessoas × jornada) dias e o mais lento define o prazo
function przProd(i, jornada, fator) {
  const q = Number(i.quantidade) || 0, j = jornada || 8;
  const horas = Object.fromEntries(Object.entries(i.horas || {}).filter(([, v]) => v).map(([k, v]) => [k, v * fator]));
  const h = przSoma(horas);
  if (!q || !h) return null;
  const modo = i.modo_equipe === 'equipe' ? 'equipe' : 'prazo';
  const r = { horas: h, hu: h / q, modo };
  const fechar = (equipe, prazo) => {
    const dias = Object.fromEntries(Object.entries(horas).map(([k, v]) => [k, v / (equipe[k] * j)]));
    const gargalo = Object.keys(dias).sort((a, b) => dias[b] - dias[a])[0];
    const d = prazo || dias[gargalo];
    Object.assign(r, { equipe, dias_prof: dias, gargalo, dias_real: dias[gargalo], dias: d, pessoas: przSoma(equipe), dia: q / d, hora: q / (d * j) });
  };
  if (modo === 'equipe') {
    const inf = i.equipe_inf || {};
    r.faltam = Object.keys(horas).filter((k) => !(Number(inf[k]) > 0));
    if (!r.faltam.length) fechar(Object.fromEntries(Object.keys(horas).map((k) => [k, Number(inf[k])])), 0);
    return r;
  }
  const d = Number(i.prazo_dias) || 0;
  if (d) {
    r.exata = Object.fromEntries(Object.entries(horas).map(([k, v]) => [k, v / (d * j)]));
    fechar(Object.fromEntries(Object.entries(r.exata).map(([k, v]) => [k, Math.max(1, Math.ceil(v - 1e-9))])), d);
  }
  return r;
}
// por unidade de repetição: quantidade, dias e equipe ÷ nº de unidades (todas as frentes ao mesmo tempo)
function przSubdividir(r, q, repeticao) {
  if (!r || !r.equipe) return [];
  return repeticao.filter((x) => x.n).map((x) => ({ ...x, quantidade: q / x.n, dias: r.dias / x.n, pessoas: r.pessoas / x.n,
    equipe: Object.fromEntries(Object.entries(r.equipe).map(([k, v]) => [k, v / x.n])) }));
}
const eqFmt = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 2 });
// tempo em dias úteis, ou em horas quando não chega a um dia
const przTempoDias = (dias, jornada) => dias >= 1 ? `${diaFmt.format(dias)} ${dias >= 2 ? 'dias' : 'dia'}` : `${diaFmt.format(dias * jornada)} h`;
const przDias = (v) => `${diaFmt.format(v)} ${v >= 2 ? 'dias úteis' : 'dia útil'}`;
// as saídas calculadas de uma linha: produção por dia e por hora, resultado, dias (no modo equipe), a pessoa de cada
// profissional, o quadro por unidade de repetição (tela) e a linha das unidades (relatório)
function przSaidas(i, obra, fator, nomes) {
  const r = przProd(i, obra.jornada, fator), u = unid(i.unidade), nm = (k) => esc((nomes && nomes[k]) || k);
  if (!r) return { dia: '—', hora: '—', res: '', dias: '—', sub: '', prof: {} };
  const pes = (n) => `${eqFmt.format(n)} ${n === 1 ? 'pessoa' : 'pessoas'}`;
  const dia = r.dia ? `${prodFmt.format(r.dia)} ${u}/dia` : '—';
  const hora = r.hora ? `${prodFmt.format(r.hora)} ${u}/h` : '—';
  const lista = r.equipe ? Object.entries(r.equipe).map(([k, v]) => `${nm(k)} ${eqFmt.format(v)}`).join(', ') : '';
  let res;
  if (r.modo === 'equipe') res = r.equipe ? `<span class="prz-ok">Termina em ${przDias(r.dias)}</span><small>Equipe de ${pes(r.pessoas)} · quem mais demora: ${nm(r.gargalo)}</small>`
    : `<span class="prz-dica">Informe a equipe de: ${r.faltam.map(nm).join(', ')}</span>`;
  else res = r.equipe ? `<span class="prz-ok">Equipe de ${pes(r.pessoas)}</span><small>${lista}</small>
      <small>Com a equipe arredondada, termina em ${przDias(r.dias_real)} (quem mais demora: ${nm(r.gargalo)})</small>`
    : '<span class="prz-dica">Informe o prazo em dias úteis para calcular a equipe</span>';
  const prof = {};
  for (const k of Object.keys(i.horas || {})) {
    if (r.modo === 'equipe') prof[k] = r.dias_prof && r.dias_prof[k] != null ? `${diaFmt.format(r.dias_prof[k])} d` : '';
    else prof[k] = r.equipe && r.equipe[k] ? `<b>${r.equipe[k]}</b><small>${diaFmt.format(r.exata[k])} exato</small>` : '<b>—</b>';
  }
  const partes = przSubdividir(r, Number(i.quantidade) || 0, obra.repeticao);
  const sub = partes.length ? `<table class="prz-subtab"><caption>Por unidade de repetição. Equipe por unidade: equipe ÷ nº de unidades, com todas as frentes ao mesmo tempo. Dias por unidade: a equipe toda numa unidade de cada vez.</caption>
      <thead><tr><th>Unidade</th><th class="num">Quant. por unidade</th><th class="num">Dias por unidade (equipe toda)</th><th>Equipe por unidade (frentes juntas)</th><th class="num">Pessoas</th></tr></thead>
      <tbody>${partes.map((x) => `<tr><td>Por ${esc(x.nome)} <small>(${x.n.toLocaleString('pt-BR')} ${x.n === 1 ? esc(x.nome) : esc(x.plural)})</small></td>
        <td class="num">${prodFmt.format(x.quantidade)} ${esc(u)}</td><td class="num">${przTempoDias(x.dias, obra.jornada)}</td>
        <td>${Object.entries(x.equipe).map(([k, v]) => `${nm(k)} <b>${eqFmt.format(v)}</b>`).join(' · ')}</td><td class="num">${eqFmt.format(x.pessoas)}</td></tr>`).join('')}</tbody></table>` : '';
  return { dia, hora, res, dias: r.modo === 'equipe' ? (r.dias ? przDias(r.dias) : '—') : '', sub, prof };
}
// filtro de etapa e subetapa do quadro de produtividade: só os serviços do pacote escolhido (guardado por orçamento)
function przFiltro(o, dados) {
  const cfg = przConfig(o.id);
  const temItens = new Set(dados.itens.filter((i) => przSoma(i.horas || {}) > 0).map((i) => i.etapa_id));
  const filhos = new Map(); for (const e of dados.etapas) { if (!filhos.has(e.pai_id)) filhos.set(e.pai_id, []); filhos.get(e.pai_id).push(e); }
  const abaixo = (id) => { const ids = [id]; for (const f of filhos.get(id) || []) ids.push(...abaixo(f.id)); return ids; };
  const comItens = (e) => abaixo(e.id).some((x) => temItens.has(x));
  const raiz = dados.etapas.filter((e) => !e.pai_id && comItens(e));
  let etapa = raiz.find((e) => String(e.id) === String(cfg.prod_etapa));
  if (cfg.prod_etapa !== 'todas' && !etapa) etapa = raiz[0];
  const subs = etapa ? (filhos.get(etapa.id) || []).filter(comItens) : [];
  const sub = subs.find((e) => String(e.id) === String(cfg.prod_sub)) || null;
  const alvo = sub || etapa;
  return { raiz, etapa, subs, sub, ids: alvo ? new Set(abaixo(alvo.id)) : null };
}
function przQuadroProd(o, dados, fator, nomes) {
  const obra = dados.obra || { jornada: 8, repeticao: [] };
  const fl = przFiltro(o, dados);
  const itensDe = new Map(); for (const i of dados.itens) if (przSoma(i.horas || {}) > 0 && (!fl.ids || fl.ids.has(i.etapa_id))) { if (!itensDe.has(i.etapa_id)) itensDe.set(i.etapa_id, []); itensDe.get(i.etapa_id).push(i); }
  const nServ = [...itensDe.values()].reduce((t, l) => t + l.length, 0);
  const tipo = obra.tipologia ? `${NOME_TIPO[obra.tipologia]}${obra.repeticao.length ? `: ${obra.repeticao.map((x) => `${x.n.toLocaleString('pt-BR')} ${x.n === 1 ? x.nome : x.plural}`).join(', ')}` : ' (sem unidades de repetição)'}` : '';
  const filtro = `<div class="prz-filtro">
      <label>Etapa<select id="prz-f-etapa"><option value="todas"${fl.etapa ? '' : ' selected'}>Todas as etapas</option>${fl.raiz.map((e) => `<option value="${e.id}"${fl.etapa && fl.etapa.id === e.id ? ' selected' : ''}>${esc(e.numero)} ${esc(e.titulo)}</option>`).join('')}</select></label>
      <label>Subetapa<select id="prz-f-sub"${fl.subs.length ? '' : ' disabled'}><option value="">${fl.subs.length ? 'Todas as subetapas' : 'Sem subetapas'}</option>${fl.subs.map((e) => `<option value="${e.id}"${fl.sub && fl.sub.id === e.id ? ' selected' : ''}>${esc(e.numero)} ${esc(e.titulo)}</option>`).join('')}</select></label>
      <span class="prz-filtro-n">${nServ} ${nServ === 1 ? 'serviço' : 'serviços'}</span></div>`;
  const linhas = dados.etapas.filter((e) => itensDe.has(e.id)).map((e) => `<tbody class="prz-prod-etapa"><tr class="prz-cab"><td class="n">${e.numero}</td><td colspan="8" class="desc">${esc(e.titulo)}</td></tr>
    ${itensDe.get(e.id).map((i) => { const sd = przSaidas(i, obra, fator, nomes); const inf = i.modo_equipe === 'equipe';
      return `<tr class="prz-item${inf ? ' prz-modo-equipe' : ''}" data-prz-linha="${i.id}"><td class="n">${i.numero}</td>
        <td class="desc">${esc(i.descricao)}</td>
        <td class="num">${qtdFmt.format(i.quantidade)} ${esc(unid(i.unidade))}</td>
        <td class="num">${horasFmt.format(przSoma(i.horas) * fator)} h</td>
        <td class="prz-prazo"><div class="prz-modo" role="group" aria-label="Como achar a equipe do item ${esc(i.numero)}">
            <button type="button" data-modo-equipe="prazo" data-prz-item="${i.id}" aria-pressed="${!inf}">Calcular pelo prazo</button>
            <button type="button" data-modo-equipe="equipe" data-prz-item="${i.id}" aria-pressed="${inf}">Equipe informada</button></div>
          ${inf ? `<output class="prz-dias" data-saida="dias">${sd.dias}</output>`
            : `<input class="prz-in" inputmode="decimal" data-prz-item="${i.id}" data-campo="prazo_dias" value="${i.prazo_dias ? qtdFmt.format(i.prazo_dias) : ''}" placeholder="—" aria-label="Prazo do item ${esc(i.numero)}, em dias úteis">`}</td>
        <td class="prz-eqs">${Object.entries(i.horas).sort((x, y) => y[1] - x[1]).map(([k]) => `<div class="prz-eq"><span>${esc(nomes[k] || k)}${przIndice(i, k, nomes)}</span>
          ${inf ? `<span class="prz-eq-in"><input class="prz-in" inputmode="decimal" data-prz-item="${i.id}" data-campo="equipe" data-prof="${esc(k)}" value="${(i.equipe_inf || {})[k] ? qtdFmt.format(i.equipe_inf[k]) : ''}" placeholder="—" aria-label="${esc(nomes[k] || k)}: pessoas no item ${esc(i.numero)}"><small data-saida-prof="${esc(k)}">${sd.prof[k] || ''}</small></span>`
            : `<output class="prz-eq-n" data-saida-prof="${esc(k)}" aria-label="${esc(nomes[k] || k)}: pessoas calculadas">${sd.prof[k] || ''}</output>`}</div>`).join('')}</td>
        <td class="num" data-saida="dia">${sd.dia}</td><td class="num" data-saida="hora">${sd.hora}</td><td class="prz-res" data-saida="res">${sd.res}</td></tr>
      <tr class="prz-sub" data-prz-sub="${i.id}"><td></td><td colspan="8" data-saida="sub">${sd.sub}</td></tr>`; }).join('')}</tbody>`).join('');
  return `<div class="prz-tit-linha"><h3 class="prz-tit">Produtividade por serviço</h3></div>
    <div class="prz-obra">
      <div>Tipologia<b>${tipo ? esc(tipo) : 'Não informada'}</b>${tipo ? '' : '<span>Informe em <a href="#" data-prz-dados>Editar dados</a> para ver a equipe por torre, pavimento, apartamento, lote ou casa.</span>'}</div>
      <label>Jornada (horas por dia útil)<input id="prz-jornada" inputmode="decimal" value="${qtdFmt.format(obra.jornada)}"></label>
    </div>
    <p class="sub">Em cada serviço, escolha: <b>Calcular pelo prazo</b> (informe os dias; a equipe de cada profissional é horas ÷ (prazo × jornada), arredondado para cima) ou <b>Equipe informada</b> (informe as pessoas de cada profissional; os dias e a produção saem da equipe, e o profissional mais lento define o prazo). O índice de cada profissional pode ser editado${fator !== 1 ? '. Horas já com a produtividade informada' : ''}.</p>
    ${filtro}
    <div class="tabela-rola"><table class="planilha prz-tab prz-prod"><thead><tr><th>Item</th><th>Serviço</th><th class="num">Quant.</th><th class="num">Horas (todos)</th><th>Prazo (dias úteis)</th><th>Índice (editável) e equipe</th><th class="num">Produção por dia</th><th class="num">Produção por hora</th><th>Resultado</th></tr></thead>${linhas}</table></div>
    <div id="prz-resultados">${przResultados(o, dados, fator, nomes)}</div>`;
}
function przLigarProd(o, dados, fator, refazer, nomes) {
  const corpo = $('#orc-corpo');
  const achar = (el) => dados.itens.find((x) => String(x.id) === el.dataset.przItem);
  // refaz as saídas de uma linha (e o quadro por unidade abaixo dela) sem redesenhar a tabela: o foco fica onde está
  const mostrar = (tr, i) => {
    const sd = przSaidas(i, dados.obra, fator, nomes);
    for (const k of ['dia', 'hora', 'res', 'dias']) { const el = tr.querySelector(`[data-saida="${k}"]`); if (el) el.innerHTML = sd[k]; }
    tr.querySelectorAll('[data-saida-prof]').forEach((el) => { el.innerHTML = sd.prof[el.dataset.saidaProf] || ''; });
    const sub = corpo.querySelector(`[data-prz-sub="${i.id}"] [data-saida="sub"]`); if (sub) sub.innerHTML = sd.sub;
    const res = corpo.querySelector('#prz-resultados'); if (res) res.innerHTML = przResultados(o, dados, fator, nomes);
  };
  const gravar = async (i, corpoReq, desfazer) => {
    if (window.sinal) sinal('Salvando…', 'salvando', 0);
    try { const n = await req(`/api/itens/${i.id}`, 'PATCH', corpoReq); ORC.atual = n; PRZ.versao = n.atualizado_em; if (window.sinal) sinal('Salvo'); return true; }
    catch (err) { desfazer(); if (window.semSinal) semSinal(); avisar(esc(err.message)); refazer(); return false; }
  };
  const gravarIndice = async (i, prof, v) => {
    if (window.sinal) sinal('Salvando…', 'salvando', 0);
    try { const n = await req(`/api/itens/${i.id}`, 'PATCH', { indice_prof: { [prof]: v } }); ORC.atual = n; if (window.sinal) sinal('Salvo'); }
    catch (err) { if (window.semSinal) semSinal(); avisar(esc(err.message)); }
    refazer();
  };
  corpo.querySelectorAll('[data-modo-equipe]').forEach((bt) => bt.addEventListener('click', async () => {
    const i = achar(bt); if (!i || bt.getAttribute('aria-pressed') === 'true') return;
    const antes = i.modo_equipe; i.modo_equipe = bt.dataset.modoEquipe;
    if (await gravar(i, { modo_equipe: bt.dataset.modoEquipe }, () => { i.modo_equipe = antes; })) {
      refazer();
      requestAnimationFrame(() => { const tr = corpo.querySelector(`[data-prz-linha="${i.id}"]`); const alvo = tr && tr.querySelector(i.modo_equipe === 'equipe' ? 'input[data-prof]' : 'input[data-campo=prazo_dias]'); if (alvo) alvo.focus(); });
    }
  }));
  corpo.querySelectorAll('.prz-ind-in').forEach((inp) => inp.addEventListener('change', () => {
    const v = inp.value.trim() === '' ? 0 : lerNum(inp.value);
    const i = achar(inp); if (!i) return;
    if (!(v >= 0)) { inp.value = huFmt.format((i.indice || {})[inp.dataset.profInd] || i.indice_base[inp.dataset.profInd]); return; }
    const base = i.indice_base[inp.dataset.profInd];
    gravarIndice(i, inp.dataset.profInd, v && Math.abs(v - base) > 1e-9 ? v : 0);
  }));
  corpo.querySelectorAll('[data-ind-voltar]').forEach((bt) => bt.addEventListener('click', (e) => {
    e.preventDefault(); const i = achar(bt); if (i) gravarIndice(i, bt.dataset.indVoltar, 0);
  }));
  corpo.querySelectorAll('[data-ind-salvar]').forEach((bt) => bt.addEventListener('click', async (e) => {
    e.preventDefault(); const i = achar(bt); if (!i) return;
    const k = bt.dataset.indSalvar, un = unid(i.unidade);
    if (!confirm(`Salvar ${huFmt.format(i.indice[k])} h/${un} de ${nomes[k] || k} na composição ${i.codigo}?\n\nO coeficiente muda na composição da base própria e o custo deste item é atualizado. Outros orçamentos que usam esta composição recebem o aviso de preço desatualizado.`)) return;
    bt.disabled = true; if (window.sinal) sinal('Salvando…', 'salvando', 0);
    try { const n = await req(`/api/itens/${i.id}/indice/composicao`, 'POST', { prof: k }); ORC.atual = n; PRZ.dados = null; await abrirOrcamento(n.id, n); if (window.sinal) sinal('Salvo na composição'); }
    catch (err) { bt.disabled = false; if (window.semSinal) semSinal(); avisar(esc(err.message)); }
  }));
  corpo.querySelectorAll('.prz-in[data-campo=prazo_dias]').forEach((inp) => inp.addEventListener('change', () => {
    const v = inp.value.trim() === '' ? 0 : lerNum(inp.value);
    if (!(v >= 0)) { inp.value = ''; return; }
    const i = achar(inp); if (!i) return;
    const antes = i.prazo_dias; i.prazo_dias = v || null; mostrar(inp.closest('tr'), i);
    gravar(i, { prazo_dias: v }, () => { i.prazo_dias = antes; });
  }));
  corpo.querySelectorAll('.prz-in[data-campo=equipe]').forEach((inp) => inp.addEventListener('change', () => {
    const v = inp.value.trim() === '' ? 0 : lerNum(inp.value);
    if (!(v >= 0)) { inp.value = ''; return; }
    const i = achar(inp); if (!i) return; const tr = inp.closest('tr');
    const eq = {}; tr.querySelectorAll('input[data-prof]').forEach((x) => { const n = x.value.trim() === '' ? 0 : lerNum(x.value); if (n > 0) eq[x.dataset.prof] = n; });
    const antes = i.equipe_inf; i.equipe_inf = eq; mostrar(tr, i);
    gravar(i, { equipe_prof: eq }, () => { i.equipe_inf = antes; });
  }));
  const fe = $('#prz-f-etapa'), fs = $('#prz-f-sub');
  const filtrar = (campos) => { przGravar(o.id, { ...przConfig(o.id), ...campos }); refazer(); requestAnimationFrame(() => { const q = $('.prz-filtro'); if (q) q.scrollIntoView({ block: 'nearest' }); }); };
  if (fe) fe.addEventListener('change', () => filtrar({ prod_etapa: fe.value, prod_sub: '' }));
  if (fs) fs.addEventListener('change', () => filtrar({ prod_sub: fs.value }));
  const jor = $('#prz-jornada');
  if (jor) jor.addEventListener('change', async () => {
    const v = lerNum(jor.value); if (!(v > 0 && v <= 24)) { jor.value = qtdFmt.format(dados.obra.jornada); return; }
    try { const n = await req(`/api/orcamentos/${o.id}`, 'PATCH', { jornada: v }); ORC.atual = n; PRZ.versao = n.atualizado_em; dados.obra.jornada = v; refazer(); }
    catch (err) { avisar(esc(err.message)); }
  });
  const link = corpo.querySelector('[data-prz-dados]');
  if (link) link.addEventListener('click', (e) => { e.preventDefault(); const b = $('#orc-editar'); if (b && !ORC.editando) b.click(); window.scrollTo({ top: 0, behavior: 'smooth' }); });
}

window.desenharPrazo = async function (o) {
  const corpo = $('#orc-corpo');
  if (!o.qtd_itens) { corpo.innerHTML = vazio('grafico', 'As horas de mão de obra aparecem quando houver itens', 'Adicione composições na aba Planilha.'); return; }
  corpo.innerHTML = '<p class="carregando">Somando as horas de mão de obra das composições…</p>';
  const dados = await przDados(o);
  if (ORC.aba !== 'prazo' || !document.body.contains(corpo)) return;
  const cfg = przConfig(o.id);
  const nomes = Object.fromEntries([...dados.profissionais, ...(dados.acompanham || []), ...dados.mensais].map((p) => [p.chave, p.nome]));
  if (!dados.profissionais.length) {
    corpo.innerHTML = vazio('grafico', 'Nenhuma hora de mão de obra nos itens', 'Os itens deste orçamento não têm profissionais em horas nas composições (insumos lançados direto ou serviços sem composição).'); return;
  }
  const prod = (Number(cfg.prod) || 100) / 100;
  const maxH = dados.profissionais[0].horas || 1;
  const itensDe = new Map(); for (const i of dados.itens) { if (!itensDe.has(i.etapa_id)) itensDe.set(i.etapa_id, []); itensDe.get(i.etapa_id).push(i); }
  const linhasProf = dados.profissionais.map((p) => `<tr><td class="desc">${esc(p.nome)}</td><td class="num">${horasFmt.format(p.horas / prod)} h</td>
      <td class="prz-barra"><span class="peso"><i style="width:${(p.horas / maxH) * 100}%"></i></span></td></tr>`).join('');
  const linhasEtapa = dados.etapas.map((e) => {
    const quem = przQuemEtapa(e); const h = przSoma(e.horas_prazo || {}); const its = itensDe.get(e.id) || [];
    const aberta = PRZ.servicos || PRZ.abertas.has(e.id);
    return `<tbody class="prz-etapa n${e.nivel}${aberta ? ' aberta' : ''}"><tr class="prz-cab">
        <td class="n">${its.length ? `<button type="button" class="recolher" data-prz-abrir="${e.id}" aria-expanded="${aberta}" aria-label="${aberta ? 'Esconder' : 'Mostrar'} os serviços de ${esc(e.numero)}">›</button>` : ''}${e.numero}</td>
        <td class="desc">${esc(e.titulo)}</td><td class="num">${h ? `${horasFmt.format(h / prod)} h` : '—'}</td>
        <td class="num">—</td><td>${quem ? esc(nomes[quem] || quem) : ''}</td></tr>
      ${aberta ? its.map((i) => `<tr class="prz-item"><td class="n">${i.numero}</td>
        <td class="desc"><span class="prz-cod">${esc(exibCod(i.base, i.codigo))} · ${esc(rotuloBase(i.base, i.codigo))}</span> ${esc(i.descricao)}
          <span class="prz-chips">${i.sem_dados ? 'Sem composição: não entra na conta.' : (i.principal ? przQuem(i, nomes) : 'Sem mão de obra em horas.')}</span></td>
        <td class="num">${i.principal ? `${horasFmt.format(przSoma(i.horas_prazo) / prod)} h` : '—'}</td><td class="num">${przHu(i, cfg)}</td><td>${i.principal ? esc(nomes[i.principal] || '') : ''}</td></tr>`).join('') : ''}</tbody>`;
  }).join('');
  corpo.innerHTML = `
    <p class="sub" style="margin-top:18px">Horas de cada profissional tiradas das composições (quantidade do item × coeficiente em h), com as composições auxiliares abertas até o fim. Os encargos complementares (alimentação, transporte, EPI, curso) não são tempo de obra e ficam de fora. As horas de cada serviço são só as do profissional dele (pedreiro, pintor, eletricista...), sem somar servente nem ajudante; serviço sem profissional, pelo servente.</p>
    <div class="prz-opcoes">
      <label>Produtividade da equipe (% da base)<input id="prz-prod" inputmode="decimal" value="${qtdFmt.format(cfg.prod)}"></label>
      <a class="botao" href="${przExcel(o, cfg)}">Planilha do Excel (.xlsx)</a>
    </div>
    <div class="prz-resumo prz-resumo-2">
      <div>Horas de quem define cada serviço<b>${horasFmt.format(dados.horas_total / prod)} h</b><span>${dados.profissionais.length} ${dados.profissionais.length === 1 ? 'profissional' : 'profissionais'}${dados.horas_todas > dados.horas_total ? ` · ${horasFmt.format(dados.horas_todas / prod)} h com quem acompanha` : ''}</span></div>
      <div>Produtividade<b>${qtdFmt.format(cfg.prod)}% da base</b><span>${prod === 1 ? 'os coeficientes das composições, sem ajuste' : 'as horas já estão ajustadas'}</span></div>
    </div>
    ${przQuadroProd(o, dados, 1 / prod, nomes)}
    <h3 class="prz-tit">Profissionais</h3>
    <table class="planilha prz-tab"><thead><tr><th>Profissional</th><th class="num">Horas dos serviços que define</th><th></th></tr></thead><tbody>${linhasProf}</tbody></table>
    ${dados.acompanham && dados.acompanham.length ? `<p class="fonte">Acompanham, sem entrar na conta: ${dados.acompanham.map((p) => `${esc(p.nome)} ${horasFmt.format(p.horas_todas / prod)} h`).join(' · ')}. Servente e ajudante só contam nos serviços sem profissional.</p>` : ''}
    ${dados.fora_producao && dados.fora_producao.length ? `<p class="fonte">Insumos de produção fora do cálculo (pagos pelo que produzem, não entram nas horas nem na equipe): ${dados.fora_producao.map(esc).join(' · ')}.</p>` : ''}
    ${dados.mensais.length ? `<p class="fonte">Acompanhamento, em meses, fora da conta: ${dados.mensais.map((p) => `${esc(p.nome)} ${num2.format(p.meses)} ${p.meses >= 2 ? 'meses' : 'mês'}`).join(' · ')}.</p>` : ''}
    <div class="prz-tit-linha"><h3 class="prz-tit">Horas por etapa e por serviço</h3><button type="button" class="link-acao" data-prz-todos>${PRZ.servicos ? 'Esconder os serviços' : 'Mostrar os serviços de todas'}</button></div>
    <table class="planilha prz-tab prz-etapas"><thead><tr><th>Item</th><th>Etapa e serviço</th><th class="num">Horas de quem define</th><th class="num">Horas por unidade</th><th>Quem define</th></tr></thead>${linhasEtapa}</table>
    <p class="fonte">O coeficiente das bases é a produtividade média de referência; ajuste a produtividade se a sua equipe rende mais ou menos. ${dados.sem_dados ? `${dados.sem_dados} ${dados.sem_dados === 1 ? 'item sem composição ficou' : 'itens sem composição ficaram'} de fora.` : ''}</p>`;
  const refazer = () => window.desenharPrazo(ORC.atual && ORC.atual.id === o.id ? ORC.atual : o);
  przLigarProd(o, dados, 1 / prod, refazer, nomes);
  $('#prz-prod').addEventListener('change', (e) => { const v = lerNum(e.target.value); if (v > 0) { cfg.prod = v; przGravar(o.id, cfg); } refazer(); });
  corpo.querySelectorAll('[data-prz-abrir]').forEach((b) => b.addEventListener('click', () => {
    const id = Number(b.dataset.przAbrir); if (PRZ.abertas.has(id)) PRZ.abertas.delete(id); else PRZ.abertas.add(id); refazer();
  }));
  corpo.querySelector('[data-prz-todos]').addEventListener('click', () => { PRZ.servicos = !PRZ.servicos; PRZ.abertas.clear(); refazer(); });
};

// resultados na tela: os serviços do pacote escolhido que já têm prazo ou equipe, com a equipe por torre, pavimento...
function przItensFiltro(o, dados) {
  const fl = przFiltro(o, dados);
  return { fl, itens: dados.itens.filter((i) => przSoma(i.horas || {}) > 0 && (!fl.ids || fl.ids.has(i.etapa_id))) };
}
function przResultados(o, dados, fator, nomes) {
  const obra = dados.obra || { jornada: 8, repeticao: [] }; const nm = (k) => esc((nomes && nomes[k]) || k);
  const { fl, itens } = przItensFiltro(o, dados);
  const pacote = fl.sub ? `${fl.sub.numero} ${fl.sub.titulo}` : fl.etapa ? `${fl.etapa.numero} ${fl.etapa.titulo}` : 'todas as etapas';
  const reps = obra.repeticao.filter((x) => x.n);
  const lin = itens.map((i) => ({ i, r: przProd(i, obra.jornada, fator) })).filter((x) => x.r && x.r.equipe);
  const cab = `<div class="prz-tit-linha"><h3 class="prz-tit">Resultados <small>${esc(pacote)} · ${lin.length} de ${itens.length} ${itens.length === 1 ? 'serviço calculado' : 'serviços calculados'}</small></h3></div>`;
  if (!lin.length) return `${cab}<p class="vazio prz-res-vazio">Informe o prazo ou a equipe nos serviços acima para ver os resultados.</p>`;
  const eq = (e) => Object.entries(e).sort((a, b) => b[1] - a[1]).map(([k, v]) => `<span class="prz-r-eq">${nm(k)} <b>${eqFmt.format(v)}</b></span>`).join('');
  return `${cab}<div class="tabela-rola"><table class="planilha prz-tab prz-resultados"><thead><tr><th>Item</th><th>Serviço</th><th class="num">Prazo</th><th>Equipe</th><th class="num">Produção por dia</th>
      ${reps.map((x) => `<th>Por ${esc(x.nome)} <small>(${x.n.toLocaleString('pt-BR')} ${x.n === 1 ? esc(x.nome) : esc(x.plural)})</small></th>`).join('')}</tr></thead>
    <tbody>${lin.map(({ i, r }) => { const u = esc(unid(i.unidade)); const partes = przSubdividir(r, Number(i.quantidade) || 0, obra.repeticao);
      return `<tr><td class="n">${i.numero}</td><td class="desc">${esc(i.descricao)}<small>${qtdFmt.format(i.quantidade)} ${u} · ${r.modo === 'equipe' ? 'equipe informada' : 'calculado pelo prazo'}</small></td>
        <td class="num"><b>${przDias(r.dias)}</b><small>${r.modo === 'equipe' ? `quem mais demora: ${nm(r.gargalo)}` : `com a equipe arredondada: ${przDias(r.dias_real)}`}</small></td>
        <td>${eq(r.equipe)}<small>${eqFmt.format(r.pessoas)} ${r.pessoas === 1 ? 'pessoa' : 'pessoas'}</small></td>
        <td class="num">${prodFmt.format(r.dia)} ${u}/dia<small>${prodFmt.format(r.hora)} ${u}/h</small></td>
        ${partes.map((x) => `<td class="prz-r-un"><b>${prodFmt.format(x.quantidade)} ${u}</b><small>${przTempoDias(x.dias, obra.jornada)} com a equipe toda</small>${eq(x.equipe)}</td>`).join('')}</tr>`; }).join('')}</tbody></table></div>
    ${reps.length ? '<p class="sub">Por unidade: quantidade ÷ nº de unidades; dias com a equipe toda numa unidade de cada vez; equipe ÷ nº de unidades, com todas as frentes ao mesmo tempo.</p>' : '<p class="sub">Informe a tipologia em Editar dados para ver os resultados por torre, pavimento, apartamento, lote ou casa.</p>'}`;
}

// folha do relatório (imprimir ou PDF), com a mesma configuração da aba
window.folhaPrazo = async function (emp, o) {
  const dados = await przDados(o); const cfg = przConfig(o.id);
  if (!dados.profissionais.length) return `<section class="folha">${cabecalhoFolha(emp, o)}<h2>Mão de obra e prazo</h2><p class="rel-nota">Os itens deste orçamento não têm profissionais em horas nas composições.</p>${rodapeFolha(o)}</section>`;
  const nomes = Object.fromEntries(dados.profissionais.map((p) => [p.chave, p.nome]));
  const itensDe = new Map(); for (const i of dados.itens) { if (!itensDe.has(i.etapa_id)) itensDe.set(i.etapa_id, []); itensDe.get(i.etapa_id).push(i); }
  return `<section class="folha">${cabecalhoFolha(emp, o)}
    <h2>Mão de obra e prazo</h2>
    <p class="rel-nota">Horas tiradas das composições, sem os encargos complementares, com produtividade de ${qtdFmt.format(cfg.prod)}% da base. As horas de cada serviço são só as do profissional dele (pedreiro, pintor, eletricista...), sem somar servente nem ajudante; serviço sem profissional, pelo servente.</p>
    <h3 class="rel-prz-primeiro">Horas por etapa e por serviço</h3>
    <table class="rel-tabela rel-niveis"><thead><tr><th>Item</th><th>Etapa e serviço</th><th class="num">Horas de quem define</th><th class="num">Horas por unidade</th><th>Quem define o prazo</th></tr></thead>
      <tbody>${dados.etapas.map((e) => { const quem = przQuemEtapa(e); const h = przSoma(e.horas_prazo || e.horas);
        return `<tr class="rel-etapa rel-n${e.nivel}"><td class="n">${e.numero}</td><td class="rel-tit">${esc(e.titulo)}</td><td class="num">${h ? horasFmt.format(h) : '—'}</td><td class="num">—</td><td>${quem ? esc(nomes[quem] || '') : ''}</td></tr>
        ${(itensDe.get(e.id) || []).map((i) => `<tr><td class="n">${i.numero}</td><td>${esc(i.descricao)}<span class="rel-prz-chips">${i.sem_dados ? 'Sem composição: não entra na conta.' : i.principal ? przQuem(i, nomes, 4) : ''}</span></td>
          <td class="num">${i.principal ? horasFmt.format(przSoma(i.horas_prazo)) : '—'}</td><td class="num">${przHu(i, cfg)}</td><td>${i.principal ? esc(nomes[i.principal] || '') : ''}</td></tr>`).join('')}`; }).join('')}</tbody>
      <tfoot><tr><td></td><td>Total</td><td class="num">${horasFmt.format(dados.etapas.filter((e) => !e.pai_id).reduce((t, e) => t + przSoma(e.horas_prazo || {}), 0))}</td><td></td><td></td></tr></tfoot></table>
    <p class="rel-nota">O coeficiente das bases é a produtividade média de referência, não a da equipe da obra.</p>
    ${rodapeFolha(o)}</section>`;
};
