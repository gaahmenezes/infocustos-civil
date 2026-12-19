// Mão de obra (aba do orçamento, sem prazo nem cronograma) e emissão de relatório por tipo.
const { chromium } = require('playwright');
const ok = (c, m) => { console.log((c ? 'OK  ' : 'FALHA ') + m); if (!c) process.exitCode = 1; };
const U = 'http://localhost:8000';
(async () => {
  const b = await chromium.launch(); const p = await b.newPage({ viewport: { width: 1440, height: 1000 } });
  const erros = []; p.on('pageerror', (e) => erros.push(e.message));
  const post = async (u, d) => (await p.request.post(U + u, { data: d })).json();
  const o = await post('/api/orcamentos', { nome: 'Teste prazo', bdi: 0 });
  const et = async (t, pai) => (await post(`/api/orcamentos/${o.id}/etapas`, { titulo: t, pai_id: pai })).etapas.find((x) => x.titulo === t).id;
  const c = await et('INFRAESTRUTURA'); const s1 = await et('Contenções', c); const s2 = await et('Movimentação de terra', c);
  for (const [e, cod, q] of [[s1, '100651', 120], [s2, '102276', 900]]) await post(`/api/orcamentos/${o.id}/itens`, { etapa_id: e, tipo: 'servico', base: 'SINAPI', codigo: cod, quantidade: q });
  const d = await (await p.request.get(`${U}/api/orcamentos/${o.id}/mao-de-obra`)).json();
  const esc = d.itens.find((i) => i.codigo === '102276');
  ok(Math.abs(esc.horas['operador de escavadeira'] - 53.48) < 0.05, `Horas do operador na escavação: ${esc.horas['operador de escavadeira']}`);
  ok(!Object.keys(esc.horas).some((k) => /alimenta|transporte|epi|curso/.test(k)), 'Encargos complementares não entram como horas');
  const cel = d.etapas.find((e) => e.id === c);
  ok(Math.abs(Object.values(cel.horas).reduce((s, v) => s + v, 0) - d.horas_todas) < 0.1, 'A célula soma as horas das subetapas');
  await p.goto(`${U}/#/orcamento/${o.id}/prazo`); await p.waitForSelector('.prz-resumo');
  const itemEst = d.itens.find((i) => i.codigo === '100651'), itemEsc = d.itens.find((i) => i.codigo === '102276');
  ok(itemEst.principal === 'armador' && itemEsc.principal === 'operador de escavadeira', `Quem define: estaca ${itemEst.principal}, escavação ${itemEsc.principal}`);
  const corpo = () => p.textContent('#orc-corpo');
  ok(!(await corpo()).includes('Profissionais') && !(await p.$('.prz-etapas')) && (d.acompanham || []).some((x) => /servente/i.test(x.nome)), 'Aba sem as tabelas de profissionais e de horas por etapa; servente segue só acompanhando');
  // sem prazo estimado, equipe, cronograma nem histograma: vários serviços correm ao mesmo tempo
  ok(!(await p.$('.gantt, .histograma, [data-prz-eq], [data-prz-junto], #prz-inicio, [data-prz-modo]')) && !/Prazo estimado/i.test(await corpo()),
    'A aba não tem prazo estimado da obra, cronograma nem histograma');
  // produtividade por serviço: equipe e prazo de cada serviço, com todos os profissionais
  const linha = await p.$('.prz-prod tr.prz-item');
  const saidas = await linha.$$('[data-saida-prof]');
  ok(saidas.length >= 2 && !(await linha.$('input[data-prof]')) && !!(await p.$('#prz-jornada')), `Equipe calculada por profissional, sem campo de equipe (${saidas.length} profissionais no 1º serviço)`);
  ok(/Informe o prazo/.test(await linha.$eval('[data-saida="res"]', (x) => x.textContent)), 'Sem prazo: pede o prazo');
  const pz = await linha.$('input[data-campo=prazo_dias]'); await pz.fill('2'); await pz.press('Tab'); await p.waitForTimeout(600);
  const res = await linha.$eval('[data-saida="res"]', (x) => x.textContent);
  const nums = await linha.$$eval('[data-saida-prof] b', (l) => l.map((x) => Number(x.textContent)));
  ok(/Equipe de \d+ pessoas?/.test(res) && /termina em/.test(res) && nums.every((n) => n >= 1), `Com o prazo, calcula a equipe de cada profissional (${nums.join(', ')}): "${res.replace(/\s+/g, ' ').trim()}"`);
  ok(!!(await p.$('#prz-f-etapa')) && /serviços?/.test(await p.textContent('.prz-filtro-n')), 'Seletor de etapa e subetapa no quadro de produtividade');
  await (await linha.$('[data-modo-equipe=equipe]')).click(); await p.waitForTimeout(1200);
  const l2 = await p.$('.prz-prod tr.prz-item'); const eqs = await l2.$$('input[data-prof]');
  for (const x of eqs) { await x.fill('2'); await x.press('Tab'); await p.waitForTimeout(300); }
  await p.waitForTimeout(500);
  const res2 = await l2.$eval('[data-saida="res"]', (x) => x.textContent);
  ok(eqs.length >= 2 && /Termina em/.test(res2) && /\d/.test(await l2.$eval('[data-saida="dias"]', (x) => x.textContent)), `Equipe informada: calcula os dias (${res2.replace(/\s+/g, ' ').trim().slice(0, 60)})`);
  const nRes = await p.$$eval('#prz-resultados .prz-resultados tbody tr', (l) => l.length);
  ok(nRes >= 1 && /calculad/.test(await p.textContent('#prz-resultados h3')), `Resultados na tela, abaixo do quadro (${nRes} serviço(s))`);
  await (await l2.$('[data-modo-equipe=prazo]')).click(); await p.waitForTimeout(1200);
  // produtividade de 50% dobra as horas
  const horas = async () => Number((await p.textContent('.prz-resumo div:nth-child(1) b')).replace(/[^\d,]/g, '').replace(',', '.'));
  const h100 = await horas();
  await p.fill('#prz-prod', '50'); await p.press('#prz-prod', 'Tab'); await p.waitForTimeout(300);
  const h50 = await horas();
  ok(Math.abs(h50 - 2 * h100) < 0.2, `Produtividade de 50% dobra as horas: ${h100} → ${h50}`);
  const href = await p.getAttribute('.prz-opcoes a.botao', 'href');
  ok(/produtividade=50/.test(href) && (await p.request.get(U + href)).ok(), 'Planilha do Excel com a produtividade informada');
  await p.fill('#prz-prod', '100'); await p.press('#prz-prod', 'Tab'); await p.waitForTimeout(300);
  for (const [t, h2] of [['mo-valor', 'Mão de obra por etapa'], ['sintetico', 'Planilha orçamentária'], ['analitico', 'Orçamento analítico'], ['abc-mat', 'Curva ABC de materiais'], ['abc-serv', 'Curva ABC de serviços'], ['prazo', 'Produtividade']]) {
    await p.goto(`${U}/#/orcamento/${o.id}/relatorio`); await p.waitForSelector('.rel-tipos');
    await p.check(`[name="rel-tipo"][value="${t}"]`); await p.waitForFunction((x) => [...document.querySelectorAll('.folha h2')].some((h) => h.textContent === x), h2);
    if (t === 'prazo') ok(!(await p.$('.rel-prz-prod')) && !/Produtividade por serviço/.test(await p.textContent('.folha')), 'Relatório de prazo sem a produtividade');
    ok(true, `Relatório ${t}: ${h2}`);
  }
  const mat = await (await p.request.get(`${U}/api/orcamentos/${o.id}/abc?tipo=insumos&so_material=true`)).json();
  ok(mat.linhas.length && !mat.linhas.some((l) => /encargos complementares/i.test(l.descricao)), 'Curva ABC de materiais sem os encargos complementares');
  ok(!erros.length, 'Sem erros na página ' + erros.join(' | '));
  await p.request.delete(`${U}/api/orcamentos/${o.id}`); await b.close();
})();
