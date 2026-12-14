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
    <h3 class="prz-tit">Profissionais</h3>
    <table class="planilha prz-tab"><thead><tr><th>Profissional</th><th class="num">Horas dos serviços que define</th><th></th></tr></thead><tbody>${linhasProf}</tbody></table>
    ${dados.acompanham && dados.acompanham.length ? `<p class="fonte">Acompanham, sem entrar na conta: ${dados.acompanham.map((p) => `${esc(p.nome)} ${horasFmt.format(p.horas_todas / prod)} h`).join(' · ')}. Servente e ajudante só contam nos serviços sem profissional.</p>` : ''}
    ${dados.mensais.length ? `<p class="fonte">Acompanhamento, em meses, fora da conta: ${dados.mensais.map((p) => `${esc(p.nome)} ${num2.format(p.meses)} ${p.meses >= 2 ? 'meses' : 'mês'}`).join(' · ')}.</p>` : ''}
    <div class="prz-tit-linha"><h3 class="prz-tit">Horas por etapa e por serviço</h3><button type="button" class="link-acao" data-prz-todos>${PRZ.servicos ? 'Esconder os serviços' : 'Mostrar os serviços de todas'}</button></div>
    <table class="planilha prz-tab prz-etapas"><thead><tr><th>Item</th><th>Etapa e serviço</th><th class="num">Horas de quem define</th><th class="num">Horas por unidade</th><th>Quem define</th></tr></thead>${linhasEtapa}</table>
    <p class="fonte">O coeficiente das bases é a produtividade média de referência; ajuste a produtividade se a sua equipe rende mais ou menos. ${dados.sem_dados ? `${dados.sem_dados} ${dados.sem_dados === 1 ? 'item sem composição ficou' : 'itens sem composição ficaram'} de fora.` : ''}</p>`;
  const refazer = () => window.desenharPrazo(o);
  $('#prz-prod').addEventListener('change', (e) => { const v = lerNum(e.target.value); if (v > 0) { cfg.prod = v; przGravar(o.id, cfg); } refazer(); });
  corpo.querySelectorAll('[data-prz-abrir]').forEach((b) => b.addEventListener('click', () => {
    const id = Number(b.dataset.przAbrir); if (PRZ.abertas.has(id)) PRZ.abertas.delete(id); else PRZ.abertas.add(id); refazer();
  }));
  corpo.querySelector('[data-prz-todos]').addEventListener('click', () => { PRZ.servicos = !PRZ.servicos; PRZ.abertas.clear(); refazer(); });
};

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
