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
const NOME_TIPO = { vertical: 'Vertical', loteamento: 'Loteamento', horizontal: 'Horizontal' };
function przProd(i, jornada, fator) {
  const q = Number(i.quantidade) || 0, h = przSoma(i.horas || {}) * fator, n = Number(i.equipe) || 0, d = Number(i.prazo_dias) || 0, j = jornada || 8;
  if (!q || !h) return null;
  const r = { horas: h, hu: h / q };
  if (n) Object.assign(r, { dia_equipe: q * n * j / h, hora_equipe: q * n / h, dias_equipe: h / (n * j) });
  if (d) Object.assign(r, { dia_prazo: q / d, hora_prazo: q / (d * j), equipe_nec: h / (d * j) });
  if (n && d) r.atende = r.dias_equipe <= d + 1e-9;
  r.dia = r.dia_equipe != null ? r.dia_equipe : r.dia_prazo;
  return r;
}
// tempo para uma quantidade, no ritmo do dia: em dias úteis, ou em horas quando não chega a um dia
function przTempo(qtd, dia, jornada) {
  if (!dia) return '';
  const dias = qtd / dia;
  return dias >= 1 ? `${diaFmt.format(dias)} ${dias >= 2 ? 'dias' : 'dia'}` : `${diaFmt.format(dias * jornada)} h`;
}
const przDias = (v) => `${diaFmt.format(v)} ${v >= 2 ? 'dias úteis' : 'dia útil'}`;
const przPessoas = (v) => { const n = Math.ceil(v - 1e-9); return `${n} ${n === 1 ? 'pessoa' : 'pessoas'}`; };
// as três colunas calculadas de uma linha (produção por dia, por hora e o resultado) e a linha das unidades de repetição
function przSaidas(i, obra, fator) {
  const r = przProd(i, obra.jornada, fator), u = unid(i.unidade);
  if (!r) return { dia: '—', hora: '—', res: '', rep: '' };
  const n = Number(i.equipe) || 0, d = Number(i.prazo_dias) || 0;
  const dia = n ? `${prodFmt.format(r.dia_equipe)} ${u}/dia${d ? `<small>preciso: ${prodFmt.format(r.dia_prazo)}</small>` : ''}` : d ? `${prodFmt.format(r.dia_prazo)} ${u}/dia<small>preciso no prazo</small>` : '—';
  const hora = n ? `${prodFmt.format(r.hora_equipe)} ${u}/h${d ? `<small>preciso: ${prodFmt.format(r.hora_prazo)}</small>` : ''}` : d ? `${prodFmt.format(r.hora_prazo)} ${u}/h<small>preciso no prazo</small>` : '—';
  let res = '';
  if (n && d) res = r.atende ? `<span class="prz-ok">Atende: entrega em ${przDias(r.dias_equipe)}</span>`
    : `<span class="prz-falta">Não atende: com ${przPessoas(n)} leva ${przDias(r.dias_equipe)}; no prazo, precisa de ${przPessoas(r.equipe_nec)}</span>`;
  else if (n) res = `Entrega em ${przDias(r.dias_equipe)}`;
  else if (d) res = `Precisa de ${przPessoas(r.equipe_nec)}`;
  else res = '<span class="prz-dica">Informe a equipe, o prazo ou os dois</span>';
  const rep = r.dia && obra.repeticao.length ? obra.repeticao.map((x) => { const qu = (Number(i.quantidade) || 0) / x.n;
    return `Por ${x.nome}: <b>${prodFmt.format(qu)} ${u}</b> · ${przTempo(qu, r.dia, obra.jornada)}`; }).join('<span class="prz-sep">|</span>') : '';
  return { dia, hora, res, rep };
}
function przQuadroProd(o, dados, fator) {
  const obra = dados.obra || { jornada: 8, repeticao: [] };
  const itensDe = new Map(); for (const i of dados.itens) if (przSoma(i.horas || {}) > 0) { if (!itensDe.has(i.etapa_id)) itensDe.set(i.etapa_id, []); itensDe.get(i.etapa_id).push(i); }
  const tipo = obra.tipologia ? `${NOME_TIPO[obra.tipologia]}${obra.repeticao.length ? `: ${obra.repeticao.map((x) => `${x.n.toLocaleString('pt-BR')} ${x.n === 1 ? x.nome : x.plural}`).join(', ')}` : ' (sem unidades de repetição)'}` : '';
  const linhas = dados.etapas.filter((e) => itensDe.has(e.id)).map((e) => `<tbody class="prz-prod-etapa"><tr class="prz-cab"><td class="n">${e.numero}</td><td colspan="8" class="desc">${esc(e.titulo)}</td></tr>
    ${itensDe.get(e.id).map((i) => { const sd = przSaidas(i, obra, fator);
      return `<tr class="prz-item" data-prz-linha="${i.id}"><td class="n">${i.numero}</td>
        <td class="desc">${esc(i.descricao)}<span class="prz-rep" data-saida="rep">${sd.rep}</span></td>
        <td class="num">${qtdFmt.format(i.quantidade)} ${esc(unid(i.unidade))}</td>
        <td class="num">${horasFmt.format(przSoma(i.horas) * fator)} h</td>
        <td class="num"><input class="prz-in" inputmode="decimal" data-prz-item="${i.id}" data-campo="equipe" value="${i.equipe ? qtdFmt.format(i.equipe) : ''}" placeholder="—" aria-label="Equipe do item ${esc(i.numero)}, em pessoas"></td>
        <td class="num"><input class="prz-in" inputmode="decimal" data-prz-item="${i.id}" data-campo="prazo_dias" value="${i.prazo_dias ? qtdFmt.format(i.prazo_dias) : ''}" placeholder="—" aria-label="Prazo do item ${esc(i.numero)}, em dias úteis"></td>
        <td class="num" data-saida="dia">${sd.dia}</td><td class="num" data-saida="hora">${sd.hora}</td><td class="prz-res" data-saida="res">${sd.res}</td></tr>`; }).join('')}</tbody>`).join('');
  return `<div class="prz-tit-linha"><h3 class="prz-tit">Produtividade por serviço</h3></div>
    <div class="prz-obra">
      <div>Tipologia<b>${tipo ? esc(tipo) : 'Não informada'}</b>${tipo ? '' : '<span>Informe em <a href="#" data-prz-dados>Editar dados</a> para ver a produção por torre, pavimento, apartamento, lote ou casa.</span>'}</div>
      <label>Jornada (horas por dia útil)<input id="prz-jornada" inputmode="decimal" value="${qtdFmt.format(obra.jornada)}"></label>
    </div>
    <p class="sub">Para cada serviço, informe a equipe (quantas pessoas, contando todos os profissionais: pedreiro, servente, ajudante...) e o prazo de entrega em dias úteis. As horas são as de todos os profissionais da composição${fator !== 1 ? ', já com a produtividade informada' : ''}.</p>
    <div class="tabela-rola"><table class="planilha prz-tab prz-prod"><thead><tr><th>Item</th><th>Serviço</th><th class="num">Quant.</th><th class="num">Horas (todos)</th><th class="num">Equipe (pessoas)</th><th class="num">Prazo (dias úteis)</th><th class="num">Produção por dia</th><th class="num">Produção por hora</th><th>Resultado</th></tr></thead>${linhas}</table></div>`;
}
function przLigarProd(o, dados, fator, refazer) {
  const corpo = $('#orc-corpo');
  corpo.querySelectorAll('.prz-in').forEach((inp) => inp.addEventListener('change', async () => {
    const v = inp.value.trim() === '' ? 0 : lerNum(inp.value);
    if (!(v >= 0)) { inp.value = ''; return; }
    const i = dados.itens.find((x) => String(x.id) === inp.dataset.przItem); if (!i) return;
    const campo = inp.dataset.campo; const antes = i[campo];
    i[campo] = v || null;
    const tr = inp.closest('tr'); const sd = przSaidas(i, dados.obra, fator);
    for (const k of ['dia', 'hora', 'res', 'rep']) { const el = tr.querySelector(`[data-saida="${k}"]`); if (el) el.innerHTML = sd[k]; }
    if (window.sinal) sinal('Salvando…', 'salvando', 0);
    try { const n = await req(`/api/itens/${i.id}`, 'PATCH', { [campo]: v }); ORC.atual = n; PRZ.versao = n.atualizado_em; if (window.sinal) sinal('Salvo'); }
    catch (err) { i[campo] = antes; if (window.semSinal) semSinal(); avisar(esc(err.message)); refazer(); }
  }));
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
    ${przQuadroProd(o, dados, 1 / prod)}
    <h3 class="prz-tit">Profissionais</h3>
    <table class="planilha prz-tab"><thead><tr><th>Profissional</th><th class="num">Horas dos serviços que define</th><th></th></tr></thead><tbody>${linhasProf}</tbody></table>
    ${dados.acompanham && dados.acompanham.length ? `<p class="fonte">Acompanham, sem entrar na conta: ${dados.acompanham.map((p) => `${esc(p.nome)} ${horasFmt.format(p.horas_todas / prod)} h`).join(' · ')}. Servente e ajudante só contam nos serviços sem profissional.</p>` : ''}
    ${dados.mensais.length ? `<p class="fonte">Acompanhamento, em meses, fora da conta: ${dados.mensais.map((p) => `${esc(p.nome)} ${num2.format(p.meses)} ${p.meses >= 2 ? 'meses' : 'mês'}`).join(' · ')}.</p>` : ''}
    <div class="prz-tit-linha"><h3 class="prz-tit">Horas por etapa e por serviço</h3><button type="button" class="link-acao" data-prz-todos>${PRZ.servicos ? 'Esconder os serviços' : 'Mostrar os serviços de todas'}</button></div>
    <table class="planilha prz-tab prz-etapas"><thead><tr><th>Item</th><th>Etapa e serviço</th><th class="num">Horas de quem define</th><th class="num">Horas por unidade</th><th>Quem define</th></tr></thead>${linhasEtapa}</table>
    <p class="fonte">O coeficiente das bases é a produtividade média de referência; ajuste a produtividade se a sua equipe rende mais ou menos. ${dados.sem_dados ? `${dados.sem_dados} ${dados.sem_dados === 1 ? 'item sem composição ficou' : 'itens sem composição ficaram'} de fora.` : ''}</p>`;
  const refazer = () => window.desenharPrazo(ORC.atual && ORC.atual.id === o.id ? ORC.atual : o);
  przLigarProd(o, dados, 1 / prod, refazer);
  $('#prz-prod').addEventListener('change', (e) => { const v = lerNum(e.target.value); if (v > 0) { cfg.prod = v; przGravar(o.id, cfg); } refazer(); });
  corpo.querySelectorAll('[data-prz-abrir]').forEach((b) => b.addEventListener('click', () => {
    const id = Number(b.dataset.przAbrir); if (PRZ.abertas.has(id)) PRZ.abertas.delete(id); else PRZ.abertas.add(id); refazer();
  }));
  corpo.querySelector('[data-prz-todos]').addEventListener('click', () => { PRZ.servicos = !PRZ.servicos; PRZ.abertas.clear(); refazer(); });
};

// produtividade no relatório: só os serviços com equipe ou prazo informados
function przFolhaProd(dados, fator) {
  const obra = dados.obra || { jornada: 8, repeticao: [] };
  const its = dados.itens.filter((i) => przSoma(i.horas || {}) > 0 && (i.equipe || i.prazo_dias));
  if (!its.length) return '';
  const etapa = new Map(dados.etapas.map((e) => [e.id, e]));
  const tipo = obra.tipologia ? `${NOME_TIPO[obra.tipologia]}${obra.repeticao.length ? `: ${obra.repeticao.map((x) => `${x.n.toLocaleString('pt-BR')} ${x.n === 1 ? x.nome : x.plural}`).join(', ')}` : ''}` : 'não informada';
  return `<h3>Produtividade por serviço</h3>
    <p class="rel-nota">Tipologia ${esc(tipo)}. Jornada de ${qtdFmt.format(obra.jornada)} h por dia útil. Horas de todos os profissionais da composição; equipe em pessoas, contando todos eles.</p>
    <table class="rel-tabela rel-prz-prod"><thead><tr><th>Item</th><th>Serviço</th><th class="num">Quant.</th><th class="num">Equipe</th><th class="num">Prazo</th><th class="num">Por dia</th><th class="num">Por hora</th><th>Resultado</th></tr></thead>
      <tbody>${its.map((i) => { const sd = przSaidas(i, obra, fator); const e = etapa.get(i.etapa_id);
        return `<tr><td class="n">${i.numero}</td><td>${esc(i.descricao)}${e ? `<span class="rel-prz-chips">${esc(e.numero)} ${esc(e.titulo)}</span>` : ''}${sd.rep ? `<span class="rel-prz-chips">${sd.rep}</span>` : ''}</td>
          <td class="num">${qtdFmt.format(i.quantidade)} ${esc(unid(i.unidade))}</td><td class="num">${i.equipe ? qtdFmt.format(i.equipe) : '—'}</td><td class="num">${i.prazo_dias ? `${qtdFmt.format(i.prazo_dias)} d` : '—'}</td>
          <td class="num">${sd.dia}</td><td class="num">${sd.hora}</td><td>${sd.res}</td></tr>`; }).join('')}</tbody></table>`;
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
    ${przFolhaProd(dados, 100 / (Number(cfg.prod) || 100))}
    ${rodapeFolha(o)}</section>`;
};
