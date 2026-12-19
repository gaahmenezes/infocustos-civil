"""Testes do orçamento: rodar com  python3 -m pytest tests -q  (dentro de app/)."""
import io
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import server  # noqa: E402

c = TestClient(server.app)


def itens_de(o):
    """Todos os itens do orçamento, na ordem da planilha (em qualquer nível)."""
    return [i for e in o['etapas'] for i in e['itens']]


@pytest.fixture()
def orc():
    o = c.post('/api/orcamentos', json={'nome': 'Escola teste', 'cliente': 'Prefeitura', 'bdi': 25}).json()
    yield o
    c.delete(f"/api/orcamentos/{o['id']}")


def test_criar_vem_com_uma_etapa(orc):
    assert orc['referencia'] == '2026-09' and len(orc['etapas']) == 1 and orc['total'] == 0


def test_item_usa_preco_da_base_e_aplica_bdi(orc):
    o = c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 100}).json()
    i = itens_de(o)[0]
    assert i['custo_unit'] == 4.91 and i['preco_unit'] == 6.14  # 4,91 × 1,25 = 6,1375 → 6,14
    assert i['total'] == 614.00 and o['custo_total'] == 491.00 and o['valor_bdi'] == 123.00
    assert i['referencia'] == '2026-09' and o['desatualizado'] is False
    # sem etapa indicada, o serviço entra numa etapa criada dentro da célula (nunca solto na célula)
    assert i['numero'] == '1.1.1' and [(e['titulo'], e['nivel']) for e in o['etapas']] == [('Obra', 1), ('Serviços preliminares', 2)]


def test_bdi_e_quantidade_recalculam(orc):
    o = c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 10}).json()
    iid = itens_de(o)[0]['id']
    o = c.patch(f"/api/itens/{iid}", json={'quantidade': 20}).json()
    assert itens_de(o)[0]['total'] == 122.80
    o = c.patch(f"/api/orcamentos/{orc['id']}", json={'bdi': 0}).json()
    assert o['total'] == 98.20


def test_codigo_inexistente_e_sem_preco(orc):
    r = c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '999999'})
    assert r.status_code == 404
    r = c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '14094'})
    assert r.status_code == 422


def test_etapas_numeracao_e_mover(orc):
    oid = orc['id']
    o = c.post(f'/api/orcamentos/{oid}/etapas', json={'titulo': 'Alvenaria'}).json()
    e2 = o['etapas'][1]['id']
    c.post(f'/api/orcamentos/{oid}/itens', json={'etapa_id': e2, 'tipo': 'insumo', 'base': 'SINAPI', 'codigo': '01379', 'quantidade': 50})
    o = c.post(f'/api/etapas/{e2}/mover', params={'direcao': 'cima'}).json()
    assert o['etapas'][0]['titulo'] == 'Alvenaria' and o['etapas'][0]['itens'][0]['numero'] == '1.1'


def test_curva_abc_servicos_e_insumos_fecham(orc):
    oid = orc['id']
    for cod, q in (('00003', 1000), ('00005', 2), ('00006', 30)):
        c.post(f'/api/orcamentos/{oid}/itens', json={'tipo': 'servico', 'base': 'ORSE', 'codigo': cod, 'quantidade': q})
    c.post(f'/api/orcamentos/{oid}/itens', json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00004', 'quantidade': 500})  # DNIT
    s = c.get(f'/api/orcamentos/{oid}/abc', params={'tipo': 'servicos'}).json()
    assert s['linhas'][0]['classe'] == 'A' and abs(s['linhas'][-1]['acumulado'] - 1) < 1e-9
    ins = c.get(f'/api/orcamentos/{oid}/abc', params={'tipo': 'insumos'}).json()
    # soma dos insumos desmontados ≈ custo direto (diferença só de arredondamento dos coeficientes)
    assert ins['total'] == pytest.approx(ins['custo_direto'], rel=0.01)
    assert any(l['codigo'] == '06111' for l in ins['linhas'])


def test_exportar_excel_tem_tres_abas_e_formulas(orc):
    c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'SINAPI', 'codigo': '103334', 'quantidade': 120})
    r = c.get(f"/api/orcamentos/{orc['id']}/exportar.xlsx")
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ['Orçamento', 'Curva ABC serviços', 'Curva ABC insumos']
    ws = wb['Orçamento']
    assert ws['H8'].value.startswith('=ROUND(G8*(1+$H$2)')  # linha 6 a célula, 7 a etapa, 8 o item


def test_duplicar(orc):
    c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 5})
    d = c.post(f"/api/orcamentos/{orc['id']}/duplicar").json()
    assert d['nome'].endswith('(cópia)') and d['total'] == c.get(f"/api/orcamentos/{orc['id']}").json()['total']
    c.delete(f"/api/orcamentos/{d['id']}")


def _envelhecer(oid, itens):
    """Simula um orçamento feito em maio: grava itens com preço e referência de 2026-05."""
    import orcamento
    with orcamento.orc() as db:
        eid = db.execute('SELECT id FROM etapa WHERE orcamento_id = ?', (oid,)).fetchone()[0]
        for n, (tipo, base, cod, q, cu) in enumerate(itens, 1):
            db.execute("""INSERT INTO item (orcamento_id, etapa_id, ordem, tipo, base, codigo, descricao, unidade, quantidade, custo_unit, referencia)
                VALUES (?,?,?,?,?,?,?,?,?,?, '2026-05')""", (oid, eid, n, tipo, base, cod, f'item {cod}', 'm2', q, cu))
        db.execute("UPDATE orcamento SET referencia = '2026-05' WHERE id = ?", (oid,))


def test_atualizar_orcamento_de_maio_para_o_mais_recente(orc):
    oid = orc['id']
    _envelhecer(oid, [('servico', 'ORSE', '00003', 100, 4.90), ('servico', 'SINAPI', '103335', 10, 139.37)])
    o = c.get(f'/api/orcamentos/{oid}').json()
    assert o['desatualizado'] is True and o['total'] == 613.00 + 1742.10  # 100 × 6,13 + 10 × 174,21
    sim = c.get(f'/api/orcamentos/{oid}/atualizacao').json()
    # atualizar para o mais recente: cada item vai ao mês mais novo da sua base (ORSE setembro; SINAPI o último carregado)
    ultimo = c.get('/api/referencia').json()['referencias'][-1]['id']
    assert sim['referencia'] == ultimo and sim['total_antes'] == o['total']
    assert [l['codigo'] for l in sim['itens']] == ['00003'] and sim['itens'][0]['custo_unit_depois'] == 4.91
    assert sim['sem_preco'][0]['codigo'] == '103335' and sim['sem_preco'][0]['motivo'] == 'saiu da base'
    assert sim['total_depois'] == 614.00 + 1742.10
    n = c.post(f'/api/orcamentos/{oid}/atualizar').json()
    itens = {i['codigo']: i for i in itens_de(n)}
    assert itens['00003']['referencia'] == '2026-09' and itens['00003']['custo_unit'] == 4.91
    assert itens['103335']['referencia'] == '2026-05' and itens['103335']['custo_unit'] == 139.37  # preço antigo preservado
    # a data-base do orçamento passa a ser a pedida (a mais recente); o item da ORSE fica com o mês dele (setembro)
    assert n['referencia'] == ultimo and n['total'] == sim['total_depois']


def test_curva_abc_usa_a_composicao_da_data_base_do_item(orc):
    _envelhecer(orc['id'], [('servico', 'SINAPI', '103335', 10, 139.37)])
    ins = c.get(f"/api/orcamentos/{orc['id']}/abc", params={'tipo': 'insumos'}).json()
    assert ins['linhas'] and ins['total'] == pytest.approx(ins['custo_direto'], rel=0.01)


def test_orcamento_de_maio_usa_precos_de_maio():
    o = c.post('/api/orcamentos', json={'nome': 'Obra em maio', 'bdi': 25, 'referencia': '2026-05'}).json()
    try:
        assert o['referencia'] == '2026-05'
        n = c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'SINAPI', 'codigo': '103335', 'quantidade': 10}).json()
        assert itens_de(n)[0]['custo_unit'] == 139.37
        n = c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 100}).json()
        assert itens_de(n)[1]['custo_unit'] == 4.90
    finally:
        c.delete(f"/api/orcamentos/{o['id']}")


def test_item_que_nao_existe_no_mes_do_orcamento(orc):
    r = c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'SINAPI', 'codigo': '103335', 'quantidade': 1})
    assert r.status_code == 404 and 'não existe em setembro/2026' in r.json()['detail']


def test_mudar_data_base_do_orcamento():
    o = c.post('/api/orcamentos', json={'nome': 'Muda mês', 'bdi': 25, 'referencia': '2026-05'}).json()
    try:
        c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 100})
        n = c.post(f"/api/orcamentos/{o['id']}/atualizar", params={'referencia': '2026-08'}).json()
        assert n['referencia'] == '2026-08' and itens_de(n)[0]['custo_unit'] == 4.90 and n['total'] == 613.00
        n = c.post(f"/api/orcamentos/{o['id']}/atualizar", params={'referencia': '2026-05'}).json()
        assert n['referencia'] == '2026-05' and n['total'] == 613.00
    finally:
        c.delete(f"/api/orcamentos/{o['id']}")


def test_divisao_do_custo_do_orcamento(orc):
    assert orc['divisao'] is None  # sem itens, não há o que dividir
    c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 100})
    o = c.post(f"/api/orcamentos/{orc['id']}/itens", json={'tipo': 'insumo', 'base': 'SINAPI', 'codigo': '04750', 'quantidade': 10}).json()
    d = o['divisao']
    assert abs(sum(d.values()) - 1) < 0.001 and set(d) == {'mo', 'mat', 'equip', 'terc'}
    # 00003/ORSE é 79,6% mão de obra (com o encargo social); o pedreiro (insumo de pessoal) entra inteiro em mão de obra
    custo = {i['codigo']: i['custo_total'] for e in o['etapas'] for i in e['itens']}
    esperado = (custo['00003'] * 0.796 + custo['04750']) / (custo['00003'] + custo['04750'])
    assert abs(d['mo'] - esperado) < 0.002
    lista = {x['id']: x for x in c.get('/api/orcamentos').json()}
    assert lista[orc['id']]['divisao'] == d


def _add(oid, cod, qtd=1, etapa=None, base='ORSE'):
    return c.post(f"/api/orcamentos/{oid}/itens", json={'tipo': 'servico', 'base': base, 'codigo': cod, 'quantidade': qtd, 'etapa_id': etapa}).json()


def test_posicionar_item_e_etapa(orc):
    oid = orc['id']
    e1 = orc['etapas'][0]['id']
    e2 = c.post(f'/api/orcamentos/{oid}/etapas', json={'titulo': 'Alvenaria'}).json()['etapas'][1]['id']
    a = _add(oid, '00003', etapa=e1)['item_criado']; b = _add(oid, '00004', etapa=e1)['item_criado']; d = _add(oid, '00005', etapa=e1)['item_criado']
    o = c.post(f'/api/itens/{d}/posicionar', params={'etapa_id': e1, 'posicao': 0}).json()
    assert [i['id'] for i in o['etapas'][0]['itens']] == [d, a, b]
    o = c.post(f'/api/itens/{a}/posicionar', params={'etapa_id': e2, 'posicao': 0}).json()
    assert [i['id'] for i in o['etapas'][0]['itens']] == [d, b] and [i['id'] for i in o['etapas'][1]['itens']] == [a]
    assert [i['numero'] for i in o['etapas'][0]['itens']] == ['1.1', '1.2'] and o['etapas'][1]['itens'][0]['numero'] == '2.1'
    o = c.post(f'/api/etapas/{e2}/posicionar', params={'posicao': 0}).json()
    assert [e['id'] for e in o['etapas']] == [e2, e1]
    assert c.post(f'/api/itens/{a}/posicionar', params={'etapa_id': 999999, 'posicao': 0}).status_code == 404


def test_desfazer_exclusao_de_item_etapa_e_orcamento():
    o = c.post('/api/orcamentos', json={'nome': 'Para desfazer', 'bdi': 20}).json()
    oid, e1 = o['id'], o['etapas'][0]['id']
    a = _add(oid, '00003', 100, e1)['item_criado']; antes = _add(oid, '00004', 2, e1)
    r = c.delete(f'/api/itens/{a}').json()
    assert r['qtd_itens'] == 1 and r['desfazer']['tipo'] == 'item'
    volta = c.post('/api/restaurar', json=r['desfazer']).json()
    assert volta['total'] == antes['total'] and [i['id'] for i in volta['etapas'][0]['itens']] == [a, antes['item_criado']]
    r = c.delete(f'/api/etapas/{e1}').json()
    assert r['qtd_itens'] == 0 and len(r['desfazer']['itens']) == 2
    assert c.post('/api/restaurar', json=r['desfazer']).json()['total'] == antes['total']
    r = c.delete(f'/api/orcamentos/{oid}').json()
    assert c.get(f'/api/orcamentos/{oid}').status_code == 404
    volta = c.post('/api/restaurar', json=r['desfazer']).json()
    assert volta['nome'] == 'Para desfazer' and volta['total'] == antes['total'] and volta['bdi'] == 20
    c.delete(f"/api/orcamentos/{volta['id']}")
    assert c.post('/api/restaurar', json={'tipo': 'item', 'itens': [{'id': 1, 'orcamento_id': 987654, 'etapa_id': 987654}]}).status_code == 404


def test_tres_niveis_celula_etapa_subetapa(orc):
    oid = orc['id']; cel = orc['etapas'][0]['id']
    et = c.post(f'/api/orcamentos/{oid}/etapas', json={'titulo': 'Fundação', 'pai_id': cel}).json()['etapa_criada']
    sub = c.post(f'/api/orcamentos/{oid}/etapas', json={'titulo': 'Radier', 'pai_id': et}).json()['etapa_criada']
    # a subetapa é o último nível
    assert c.post(f'/api/orcamentos/{oid}/etapas', json={'titulo': 'Demais', 'pai_id': sub}).status_code == 422
    c.post(f'/api/orcamentos/{oid}/itens', json={'etapa_id': cel, 'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 10})
    c.post(f'/api/orcamentos/{oid}/itens', json={'etapa_id': et, 'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 20})
    o = c.post(f'/api/orcamentos/{oid}/itens', json={'etapa_id': sub, 'tipo': 'servico', 'base': 'ORSE', 'codigo': '00003', 'quantidade': 30}).json()
    pos = {e['titulo']: e for e in o['etapas']}
    assert [(e['numero'], e['nivel']) for e in o['etapas']] == [('1', 1), ('1.2', 2), ('1.2.2', 3)]
    assert [i['numero'] for e in o['etapas'] for i in e['itens']] == ['1.1', '1.2.1', '1.2.2.1']
    unit = pos['Radier']['itens'][0]['total'] / 30
    assert abs(pos['Fundação']['total'] - 50 * unit) < 0.05 and abs(pos['Obra']['total'] - o['total']) < 0.01  # o total de cima soma o de dentro
    # subir: a subetapa vira etapa, logo depois da antiga mãe; descer: volta para dentro da irmã de cima
    o = c.post(f'/api/etapas/{sub}/nivel?sentido=subir').json()
    assert [(e['titulo'], e['numero'], e['nivel']) for e in o['etapas']] == [('Obra', '1', 1), ('Fundação', '1.2', 2), ('Radier', '1.3', 2)]
    o = c.post(f'/api/etapas/{sub}/nivel?sentido=descer').json()
    assert [(e['titulo'], e['nivel']) for e in o['etapas']] == [('Obra', 1), ('Fundação', 2), ('Radier', 3)]
    assert c.post(f'/api/etapas/{cel}/nivel?sentido=subir').status_code == 422  # a célula já é o nível mais alto
    # descer uma célula que tem etapa com subetapa não cabe (passaria de três níveis)
    cel2 = c.post(f'/api/orcamentos/{oid}/etapas', json={'titulo': 'Torre B'}).json()['etapa_criada']
    assert c.post(f'/api/etapas/{cel}/nivel?sentido=descer').status_code == 422
    o = c.post(f'/api/etapas/{cel2}/nivel?sentido=descer').json()
    assert next(e for e in o['etapas'] if e['id'] == cel2)['nivel'] == 2
    # excluir a célula leva tudo o que está dentro; desfazer devolve os três níveis
    r = c.delete(f'/api/etapas/{cel}').json()
    assert r['etapas'] == [] and r['qtd_itens'] == 0
    o = c.post('/api/restaurar', json=r['desfazer']).json()
    assert [(e['titulo'], e['nivel']) for e in o['etapas']] == [('Obra', 1), ('Fundação', 2), ('Radier', 3), ('Torre B', 2)] and o['qtd_itens'] == 3
    # duplicar mantém os níveis; o Excel soma cada nível
    d = c.post(f'/api/orcamentos/{oid}/duplicar').json()
    assert [(e['titulo'], e['nivel']) for e in d['etapas']] == [('Obra', 1), ('Fundação', 2), ('Radier', 3), ('Torre B', 2)] and d['total'] == o['total']
    c.delete(f"/api/orcamentos/{d['id']}")
    wb = load_workbook(io.BytesIO(c.get(f'/api/orcamentos/{oid}/exportar.xlsx').content))
    assert any(str(x.value or '').startswith('=') and 'I' in str(x.value) for x in wb.active['I'])


def test_detalhe_do_sienge_entra_na_descricao_quando_falta():
    import proprias
    with proprias.gravando() as g:
        g.execute("INSERT INTO insumo_proprio (descricao, unidade, tipo, preco, codigo_origem) VALUES (?, ?, ?, ?, ?)",
                  ('Cimento', 'kg', 'MATERIAL', 0.74, '924#cpiif40'))
        g.execute("INSERT INTO insumo_proprio (descricao, unidade, tipo, preco, codigo_origem) VALUES (?, ?, ?, ?, ?)",
                  ('Cimento / Detalhe: CP-V ARI', 'kg', 'MATERIAL', 0.80, '924#cpvari'))
    with proprias.orc() as l:
        d = {r['codigo_origem']: r['descricao'] for r in l.execute("SELECT codigo_origem, descricao FROM insumo_proprio WHERE codigo_origem LIKE '924#%'")}
    assert d['924#cpiif40'] == 'Cimento / Detalhe: CPIIF40'      # faltava: transcrito
    assert d['924#cpvari'] == 'Cimento / Detalhe: CP-V ARI'      # já tinha: não muda
    with proprias.gravando() as g:
        g.execute("DELETE FROM insumo_proprio WHERE codigo_origem LIKE '924#%'")


def test_detalhe_repetido_sai_da_descricao():
    import proprias
    desc = 'Tela aço soldada nervurada / Detalhe: CA-60, Q-61, malha 15x15cm, ferro 3.4mm, painel 2,45x6,0m, (0,97kg/m²), Telcon ou similar'
    det = 'ca60q61malha15x15cmferro34mmpainel245x60m097kgmtelconousimilar'
    with proprias.gravando() as g:
        # como ficou depois da transcrição antiga: o detalhe repetido no fim, em maiúsculas e grudado
        g.execute("INSERT INTO insumo_proprio (descricao, unidade, tipo, preco, codigo_origem) VALUES (?, ?, ?, ?, ?)",
                  (f'{desc} / Detalhe: {det.upper()}', 'm2', 'MATERIAL', 7.39, f'3618#{det}'))
        # transcrição legítima (o detalhe faltava): fica
        g.execute("INSERT INTO insumo_proprio (descricao, unidade, tipo, preco, codigo_origem) VALUES (?, ?, ?, ?, ?)",
                  ('Areia / Detalhe: GROSSA', 'm3', 'MATERIAL', 120, '25#grossa'))
    with proprias.orc() as l:
        d = {r['codigo_origem']: r['descricao'] for r in l.execute("SELECT codigo_origem, descricao FROM insumo_proprio WHERE codigo_origem IN (?, ?)", (f'3618#{det}', '25#grossa'))}
    assert d[f'3618#{det}'] == desc
    assert d['25#grossa'] == 'Areia / Detalhe: GROSSA'
    with proprias.gravando() as g:
        g.execute("DELETE FROM insumo_proprio WHERE codigo_origem IN (?, ?)", (f'3618#{det}', '25#grossa'))


def test_tipologia_e_produtividade_por_servico():
    import math
    import prazo
    o = c.post('/api/orcamentos', json={'nome': 'Residencial', 'bdi': 25, 'tipologia': 'vertical',
                                         'torres': 2, 'pavimentos': 10, 'aptos_pavimento': 4, 'unidades': 99}).json()
    try:
        assert (o['tipologia'], o['torres'], o['pavimentos'], o['aptos_pavimento'], o['unidades']) == ('vertical', 2, 10, 4, None)
        o = c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'SINAPI', 'codigo': '87878', 'quantidade': 800}).json()
        i = itens_de(o)[0]
        d = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()
        horas = d['itens'][0]['horas']  # todos os profissionais da composição
        assert len(horas) >= 2
        o = c.patch(f"/api/itens/{i['id']}", json={'prazo_dias': 2}).json()
        d = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()
        assert d['obra']['jornada'] == 8 and [(x['nome'], x['n']) for x in d['obra']['repeticao']] == [('torre', 2), ('pavimento', 20), ('apartamento', 80)]
        it = d['itens'][0]
        assert it['prazo_dias'] == 2
        r = prazo.produtividade(it, 8)
        # a equipe sai do prazo: horas de cada profissional ÷ (prazo × jornada), arredondado para cima
        assert r['equipe'] == {k: max(1, math.ceil(v / 16 - 1e-9)) for k, v in horas.items()}
        assert r['pessoas'] == sum(r['equipe'].values())
        dias = {k: horas[k] / (r['equipe'][k] * 8) for k in horas}
        g = max(dias, key=dias.get)
        assert r['gargalo'] == g and math.isclose(r['dias_real'], dias[g]) and r['dias_real'] <= 2 + 1e-9
        assert math.isclose(r['dia'], 400) and math.isclose(r['hora'], 50)
        # sem prazo, não há equipe
        assert 'equipe' not in prazo.produtividade({**it, 'prazo_dias': None}, 8)
        # jornada própria e troca de tipologia (os dados de repetição que não valem saem)
        o = c.patch(f"/api/orcamentos/{o['id']}", json={'jornada': 8.8}).json()
        assert c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['obra']['jornada'] == 8.8
        o = c.patch(f"/api/orcamentos/{o['id']}", json={'tipologia': 'loteamento'}).json()
        o = c.patch(f"/api/orcamentos/{o['id']}", json={'unidades': 300}).json()
        assert (o['tipologia'], o['torres'], o['unidades']) == ('loteamento', None, 300)
        assert [(x['nome'], x['n']) for x in c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['obra']['repeticao']] == [('lote', 300)]
        # a planilha do Excel ganha a aba de produtividade
        x = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra.xlsx")
        assert x.status_code == 200
        import io, openpyxl
        assert 'Produtividade' in openpyxl.load_workbook(io.BytesIO(x.content)).sheetnames
        # a cópia leva tipologia, repetição, equipe e prazo
        cp = c.post(f"/api/orcamentos/{o['id']}/duplicar").json()
        assert cp['tipologia'] == 'loteamento' and cp['unidades'] == 300 and itens_de(cp)[0]['prazo_dias'] == 2
        c.delete(f"/api/orcamentos/{cp['id']}")
    finally:
        c.delete(f"/api/orcamentos/{o['id']}")


def test_indice_editavel_e_salvo_na_composicao_propria():
    bid = c.post('/api/proprias/bases', json={'nome': 'Base índice'}).json()['id']
    ped = c.post('/api/proprias/insumos', json={'descricao': 'Pedreiro índice', 'unidade': 'h', 'tipo': 'MAO_DE_OBRA', 'preco': 20.0, 'base_id': bid}).json()['codigo']
    ser = c.post('/api/proprias/insumos', json={'descricao': 'Servente índice', 'unidade': 'h', 'tipo': 'MAO_DE_OBRA', 'preco': 10.0, 'base_id': bid}).json()['codigo']
    k = c.post('/api/proprias/composicoes', json={'descricao': 'Reboco índice', 'unidade': 'm2', 'base_id': bid}).json()['codigo']
    c.post(f'/api/proprias/composicoes/{k}/itens', json={'tipo': 'insumo', 'base': 'PROPRIA', 'codigo': ped, 'qtd': 0.5})
    c.post(f'/api/proprias/composicoes/{k}/itens', json={'tipo': 'insumo', 'base': 'PROPRIA', 'codigo': ser, 'qtd': 0.25})
    o = c.post('/api/orcamentos', json={'nome': 'Índice', 'bdi': 0}).json()
    o2 = None
    try:
        o = c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'PROPRIA', 'codigo': k, 'quantidade': 100}).json()
        assert o['custo_total'] == 1250.0
        i = itens_de(o)[0]
        it = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['itens'][0]
        prof = next(x for x in it['horas'] if x.startswith('pedreiro'))
        assert it['indice_base'][prof] == 0.5 and it['indice'] == {} and it['salva_na_composicao'] and it['horas'][prof] == 50
        # editar o índice só muda as horas da simulação, não o custo
        o = c.patch(f"/api/itens/{i['id']}", json={'indice_prof': {prof: 0.4}}).json()
        assert o['custo_total'] == 1250.0
        it = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['itens'][0]
        assert it['indice'] == {prof: 0.4} and it['indice_base'][prof] == 0.5 and it['horas'][prof] == 40
        # 0 volta ao índice da composição
        c.patch(f"/api/itens/{i['id']}", json={'indice_prof': {prof: 0}})
        assert c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['itens'][0]['indice'] == {}
        assert c.post(f"/api/itens/{i['id']}/indice/composicao", json={'prof': prof}).status_code == 422
        # salvar na composição: muda o coeficiente, o custo e sai da simulação
        c.patch(f"/api/itens/{i['id']}", json={'indice_prof': {prof: 0.4}})
        o = c.post(f"/api/itens/{i['id']}/indice/composicao", json={'prof': prof}).json()
        assert o['custo_total'] == 1050.0  # 100 × (0,4 × 20 + 0,25 × 10)
        comp = c.get(f'/api/proprias/composicoes/{k}').json()
        assert sorted(round(x['qtd'], 6) for x in comp['itens']) == [0.25, 0.4]
        it = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['itens'][0]
        assert it['indice'] == {} and it['indice_base'][prof] == 0.4
        # composição oficial: o índice vale na simulação, mas não sobe para a SINAPI
        o2 = c.post('/api/orcamentos', json={'nome': 'Índice oficial', 'bdi': 0}).json()
        o2 = c.post(f"/api/orcamentos/{o2['id']}/itens", json={'tipo': 'servico', 'base': 'SINAPI', 'codigo': '87878', 'quantidade': 100}).json()
        j = itens_de(o2)[0]
        it = c.get(f"/api/orcamentos/{o2['id']}/mao-de-obra").json()['itens'][0]
        pk = next(iter(it['horas']))
        assert not it['salva_na_composicao']
        c.patch(f"/api/itens/{j['id']}", json={'indice_prof': {pk: 0.1}})
        assert c.get(f"/api/orcamentos/{o2['id']}/mao-de-obra").json()['itens'][0]['horas'][pk] == 10
        assert c.post(f"/api/itens/{j['id']}/indice/composicao", json={'prof': pk}).status_code == 409
        # a cópia do orçamento leva o índice editado
        dup = c.post(f"/api/orcamentos/{o2['id']}/duplicar").json()
        assert itens_de(dup)[0]['indice_prof']
        c.delete(f"/api/orcamentos/{dup['id']}")
    finally:
        c.delete(f"/api/orcamentos/{o['id']}")
        if o2:
            c.delete(f"/api/orcamentos/{o2['id']}")


def test_insumos_de_producao_ficam_fora_da_mao_de_obra():
    import prazo
    assert prazo.eh_producao('PEDREIRO PRODUÇÃO') and prazo.eh_producao('Servente - producao') and not prazo.eh_producao('Pedreiro')
    bid = c.post('/api/proprias/bases', json={'nome': 'Base produção'}).json()['id']
    mk = lambda d: c.post('/api/proprias/insumos', json={'descricao': d, 'unidade': 'h', 'tipo': 'MAO_DE_OBRA', 'preco': 10.0, 'base_id': bid}).json()['codigo']
    ped, ped_p, ser_p = mk('Pedreiro'), mk('Pedreiro produção'), mk('Servente - produção')
    k = c.post('/api/proprias/composicoes', json={'descricao': 'Alvenaria produção', 'unidade': 'm2', 'base_id': bid}).json()['codigo']
    for cod, q in ((ped, 0.5), (ped_p, 0.8), (ser_p, 0.6)):
        c.post(f'/api/proprias/composicoes/{k}/itens', json={'tipo': 'insumo', 'base': 'PROPRIA', 'codigo': cod, 'qtd': q})
    o = c.post('/api/orcamentos', json={'nome': 'Produção', 'bdi': 0}).json()
    try:
        o = c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'PROPRIA', 'codigo': k, 'quantidade': 100}).json()
        d = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()
        assert list(d['itens'][0]['horas'].values()) == [50]  # só o pedreiro por hora
        assert d['fora_producao'] == ['Pedreiro produção', 'Servente - produção']
        assert o['custo_total'] == 1900.0  # o custo continua com todos os insumos
    finally:
        c.delete(f"/api/orcamentos/{o['id']}")


def test_equipe_informada_e_subdivisao_por_unidade():
    import math
    import prazo
    o = c.post('/api/orcamentos', json={'nome': 'Equipe informada', 'bdi': 0, 'tipologia': 'vertical', 'torres': 2, 'pavimentos': 10, 'aptos_pavimento': 4}).json()
    try:
        o = c.post(f"/api/orcamentos/{o['id']}/itens", json={'tipo': 'servico', 'base': 'SINAPI', 'codigo': '87878', 'quantidade': 1600}).json()
        i = itens_de(o)[0]
        it = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['itens'][0]
        assert it['modo_equipe'] == 'prazo'
        horas = it['horas']
        eq = {k: 2 for k in horas}
        c.patch(f"/api/itens/{i['id']}", json={'modo_equipe': 'equipe', 'equipe_prof': eq})
        d = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()
        it = d['itens'][0]
        assert it['modo_equipe'] == 'equipe' and it['equipe_inf'] == {k: 2.0 for k in horas}
        r = prazo.produtividade(it, 8)
        dias = max(h / (2 * 8) for h in horas.values())  # o profissional mais lento define o prazo
        assert r['modo'] == 'equipe' and math.isclose(r['dias'], dias) and math.isclose(r['dia'], 1600 / dias)
        assert r['pessoas'] == 2 * len(horas)
        # equipe ÷ unidades: 2 torres, 20 pavimentos, 80 apartamentos
        sub = prazo.subdividir(r, 1600, d['obra']['repeticao'])
        assert [(x['nome'], x['quantidade'], x['pessoas']) for x in sub] == [('torre', 800, r['pessoas'] / 2), ('pavimento', 80, r['pessoas'] / 20), ('apartamento', 20, r['pessoas'] / 80)]
        assert all(math.isclose(x['dias'], dias / x['n']) and x['equipe'] == {k: 2 / x['n'] for k in horas} for x in sub)
        # equipe incompleta: pede quem falta
        r2 = prazo.produtividade({**it, 'equipe_inf': {next(iter(horas)): 3}}, 8)
        assert 'equipe' not in r2 and len(r2['faltam']) == len(horas) - 1
        # volta para o prazo: a equipe informada fica guardada; o Excel e a cópia levam o modo
        x = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra.xlsx"); assert x.status_code == 200
        cp = c.post(f"/api/orcamentos/{o['id']}/duplicar").json()
        assert itens_de(cp)[0]['modo_equipe'] == 'equipe'
        c.delete(f"/api/orcamentos/{cp['id']}")
        c.patch(f"/api/itens/{i['id']}", json={'modo_equipe': 'prazo'})
        it = c.get(f"/api/orcamentos/{o['id']}/mao-de-obra").json()['itens'][0]
        assert it['modo_equipe'] == 'prazo' and it['equipe_inf'] == {k: 2.0 for k in horas}
    finally:
        c.delete(f"/api/orcamentos/{o['id']}")
