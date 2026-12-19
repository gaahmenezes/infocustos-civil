"""Mão de obra e prazo do orçamento: horas de cada profissional por serviço e por etapa, e o prazo estimado.

As horas vêm das composições: quantidade do item x coeficiente de cada profissional (em h por unidade), com as
composições auxiliares abertas até o fim. Os encargos complementares (alimentação, transporte, curso de capacitação...)
ficam de fora: não são tempo de trabalho na obra. Profissional em "mês" (encarregado, engenheiro) não entra na conta
do prazo: aparece à parte, como acompanhamento.

Prazo de um serviço = horas do profissional dele / (equipe x jornada x produtividade): só o profissional (pedreiro,
pintor...), sem somar servente nem ajudante; serviço sem profissional, pelo servente. Num grupo de serviços, cada
profissional soma as horas dos serviços que ele define, e vale o maior.
As etapas correm em sequência, na ordem do orçamento: o prazo de cada nível é a soma dos de dentro.
"""
import io
import json
import math
import re
import unicodedata
from collections import defaultdict

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

import orcamento as orc_mod

router = APIRouter(prefix='/api')
UNIDADE_HORA = {'h'}
UNIDADE_MES = {'mes', 'mês'}
CATEGORIA_MO = {'PESSOAL', 'MÃO DE OBRA', 'MAO_DE_OBRA'}
_LIMPAR = re.compile(r'\((?:horista|mensalista)\)|-\s*(?:horista|mensalista)\b|com encargos complementares', re.I)


def _sem_acento(t):
    return ''.join(ch for ch in unicodedata.normalize('NFKD', t) if not unicodedata.combining(ch))


def profissional(descricao):
    """Nome do profissional sem "(horista)" e afins, e a chave que junta o mesmo profissional vindo de bases diferentes."""
    nome = re.sub(r'\s+', ' ', _LIMPAR.sub('', descricao or '')).strip(' ,-')
    nome = nome[:1].upper() + nome[1:].lower() if nome.isupper() else nome[:1].upper() + nome[1:]
    return _sem_acento(nome.lower()), nome


_PRODUCAO = re.compile(r'produ[cç][aã]o', re.I)


def eh_producao(descricao):
    """Insumo de mão de obra por produção (ex.: "Pedreiro produção", "Servente - produção"): pago pelo que produz,
    não entra nas horas, na equipe nem no prazo."""
    return bool(_PRODUCAO.search(_sem_acento(descricao or '')) or _PRODUCAO.search(descricao or ''))


def _somar(destino, descricao, unidade, qtd):
    if not qtd:
        return
    if eh_producao(descricao):  # fica registrado à parte (chave com ~), só para a tela dizer o que saiu da conta
        destino.setdefault('~' + profissional(descricao)[0], {'nome': profissional(descricao)[1], 'h': 0.0, 'mes': 0.0, 'fora': True})
        return
    chave, nome = profissional(descricao)
    un = (unidade or '').strip().lower()
    tipo = 'h' if un in UNIDADE_HORA else ('mes' if un in UNIDADE_MES else None)
    if not tipo:
        return
    d = destino.setdefault(chave, {'nome': nome, 'h': 0.0, 'mes': 0.0})
    d[tipo] += qtd


def _oficial(b, base, codigo, fator, ref, destino):
    acc = defaultdict(lambda: {'qtd': 0.0, 'custo': 0.0})
    if not orc_mod.explodir(b, base, codigo, fator, acc, ref=ref, sem_compl=True):
        return False
    for (_, _, secao), a in acc.items():
        if secao == 'MAO_DE_OBRA':
            _somar(destino, a['descricao'], a['unidade'], a['qtd'])
    return True


def _propria(b, calc, codigo, fator, destino, prof=0):
    import proprias
    comp = calc.composicao(codigo)
    for it in comp['itens']:
        q = fator * (it['qtd'] or 0)
        if it['base'] == proprias.BASE:
            if it['eh_servico'] and prof < 6:
                _propria(b, calc, it['codigo'], q, destino, prof + 1)
            elif it['secao'] == 'MAO_DE_OBRA':
                _somar(destino, it['descricao'], it['unidade'], q)
        elif it['eh_servico']:
            _oficial(b, it['base'], it['codigo'], q, it['referencia'], destino)
        elif it['secao'] == 'MAO_DE_OBRA':
            _somar(destino, it['descricao'], it['unidade'], q)
    return True


def horas_do_item(b, i, ref_orc):
    """{chave: {nome, h, mes}} de um item do orçamento; None se o item não tem como dizer (serviço sem composição)."""
    destino = {}
    ref = i['referencia'] or ref_orc
    if i['base'] == 'PROPRIA':
        import proprias
        try:
            with proprias._calculo(ref) as calc:
                if i['tipo'] == 'servico':
                    _propria(b, calc, i['codigo'], i['quantidade'], destino)
                else:
                    ins = calc.insumo_proprio(i['codigo'])
                    if ins and ins['secao'] == 'MAO_DE_OBRA':
                        _somar(destino, ins['descricao'], ins['unidade'], i['quantidade'])
        except Exception:  # composição própria apagada ou com erro: fica sem dados
            return None
        return destino
    if i['tipo'] == 'servico':
        return destino if _oficial(b, i['base'], i['codigo'], i['quantidade'], i['referencia'], destino) else None
    r = b.execute('SELECT categoria FROM item_busca WHERE tipo = ? AND base = ? AND codigo = ? AND referencia = ?',
                  ('insumo', i['base'], i['codigo'], ref)).fetchone()
    if r and (r['categoria'] or '').upper() in CATEGORIA_MO:
        _somar(destino, i['descricao'], i['unidade'], i['quantidade'])
    return destino


# Quem define o prazo de um serviço: o profissional dele (pedreiro, pintor, eletricista, operador...), só as horas dele,
# sem somar servente, ajudante nem encarregado. Serviço sem profissional: o servente (ou, sem servente, o ajudante).
APOIO = ('servente', 'ajudante', 'auxiliar', 'meio oficial', 'meio-oficial')
SUPERVISAO = ('encarregado', 'engenheiro', 'mestre de obra', 'apontador', 'almoxarife', 'vigia', 'vigilante',
              'tecnico de seguranca', 'tecnico em seguranca', 'arquiteto', 'desenhista')


def papel(chave):
    if any(x in chave for x in SUPERVISAO):
        return 'supervisao'
    if any(x in chave for x in APOIO):
        return 'apoio'
    return 'profissional'


def principal(horas):
    """O profissional que define o prazo de um serviço (o de mais horas, se houver mais de um)."""
    if not horas:
        return None
    for escolha in (lambda k: papel(k) == 'profissional', lambda k: 'servente' in k, lambda k: papel(k) == 'apoio', lambda k: True):
        cands = [k for k in horas if escolha(k)]
        if cands:
            return max(cands, key=lambda k: horas[k])


def mao_de_obra(o):
    """Horas por item, por etapa (com o que está dentro) e por profissional, do orçamento já calculado `o`."""
    profs, itens, sem_dados, fora = {}, [], 0, set()
    por_etapa = defaultdict(lambda: defaultdict(float))
    prazo_etapa = defaultdict(lambda: defaultdict(float))  # só as horas de quem define o prazo de cada serviço
    with orc_mod._base_conn() as b:
        for e in o['etapas']:
            for i in e['itens']:
                h = horas_do_item(b, i, o['referencia'])
                if h is None:
                    sem_dados += 1
                horas, base_ind, editado = {}, {}, {}
                q = i['quantidade'] or 0
                ind = _equipe(i.get('indice_prof'))  # índice editado na simulação: troca as horas do profissional
                for k, v in list((h or {}).items()):
                    if v.get('fora'):
                        fora.add(v['nome']); continue
                    p = profs.setdefault(k, {'chave': k, 'nome': v['nome'], 'horas': 0.0, 'meses': 0.0, 'horas_prazo': 0.0})
                    hk = v['h']
                    if hk and q > 0:
                        base_ind[k] = round(hk / q, 6)
                        if ind.get(k):
                            editado[k] = ind[k]; hk = ind[k] * q
                    p['horas'] += hk; p['meses'] += v['mes']
                    if hk:
                        horas[k] = round(hk, 4)
                        por_etapa[e['id']][k] += hk
                quem = principal(horas)
                if quem:
                    prazo_etapa[e['id']][quem] += horas[quem]
                    profs[quem]['horas_prazo'] += horas[quem]
                itens.append({'id': i['id'], 'numero': i['numero'], 'etapa_id': e['id'], 'tipo': i['tipo'], 'base': i['base'],
                              'codigo': i['codigo'], 'descricao': i['descricao'], 'unidade': i['unidade'], 'quantidade': i['quantidade'],
                              'horas': horas, 'principal': quem, 'horas_prazo': {quem: horas[quem]} if quem else {}, 'sem_dados': h is None,
                              'prazo_dias': i.get('prazo_dias'), 'modo_equipe': 'equipe' if i.get('modo_equipe') == 'equipe' else 'prazo',
                              'equipe_inf': _equipe(i.get('equipe_prof')),
                              'indice_base': base_ind, 'indice': editado,
                              'salva_na_composicao': i['base'] == 'PROPRIA' and i['tipo'] == 'servico'})
    # cada nível soma o que está dentro (as etapas vêm na ordem da planilha: as de dentro logo depois da mãe)
    etapas = [{'id': e['id'], 'numero': e['numero'], 'nivel': e['nivel'], 'titulo': e['titulo'], 'pai_id': e.get('pai_id'),
               'horas_proprias': {k: round(v, 4) for k, v in por_etapa[e['id']].items()},
               'horas_prazo_proprias': {k: round(v, 4) for k, v in prazo_etapa[e['id']].items()}} for e in o['etapas']]
    for campo, fonte in (('horas', por_etapa), ('horas_prazo', prazo_etapa)):
        soma = {e['id']: defaultdict(float, fonte[e['id']]) for e in etapas}
        for e in reversed(etapas):
            if e['pai_id'] in soma:
                for k, v in soma[e['id']].items():
                    soma[e['pai_id']][k] += v
        for e in etapas:
            e[campo] = {k: round(v, 4) for k, v in soma[e['id']].items() if v}
    # a tabela de profissionais segue a mesma regra do prazo: cada um com as horas dos serviços que ele define;
    # quem só acompanha (servente, ajudante, encarregado nos serviços com profissional) fica à parte, sem entrar na conta
    lista = sorted(profs.values(), key=lambda p: (-p['horas_prazo'], -p['horas'], -p['meses']))
    for p in lista:
        p['horas_todas'] = round(p['horas'], 2)
        p['horas'], p['meses'], p['horas_prazo'] = round(p['horas_prazo'], 2), round(p['meses'], 4), round(p['horas_prazo'], 2)
    return {'profissionais': [p for p in lista if p['horas'] > 0],
            'acompanham': [p for p in lista if p['horas'] == 0 and p['horas_todas'] > 0],
            'mensais': [p for p in lista if p['meses'] > 0 and p['horas_todas'] == 0],
            'etapas': etapas, 'itens': itens, 'sem_dados': sem_dados, 'obra': obra(o), 'fora_producao': sorted(fora),
            'horas_total': round(sum(p['horas'] for p in lista), 2),
            'horas_todas': round(sum(p['horas_todas'] for p in lista), 2)}


class SalvarIndice(BaseModel):
    prof: str = Field(..., min_length=1, max_length=80)


@router.post('/itens/{iid}/indice/composicao')
def salvar_indice(iid: int, d: SalvarIndice):
    """Leva o índice editado de um profissional para a composição própria do item (ajusta o coeficiente dele)."""
    import proprias
    with orc_mod.orc() as c:
        i = c.execute('SELECT * FROM item WHERE id = ?', (iid,)).fetchone()
        if not i:
            raise HTTPException(404, 'Item não encontrado.')
        o = c.execute('SELECT referencia FROM orcamento WHERE id = ?', (i['orcamento_id'],)).fetchone()
    if i['base'] != 'PROPRIA' or i['tipo'] != 'servico':
        raise HTTPException(409, 'Só dá para salvar na composição quando ela é de base própria. Composições da SINAPI, ORSE e SICRO não podem ser alteradas.')
    novo = _equipe(i['indice_prof']).get(d.prof)
    if not novo:
        raise HTTPException(422, 'Edite o índice deste profissional antes de salvar na composição.')
    ref = i['referencia'] or o['referencia']
    destino = {}
    with orc_mod._base_conn() as b, proprias._calculo(ref) as calc:
        comp = calc.composicao(i['codigo'])
        _propria(b, calc, i['codigo'], 1.0, destino)
    atual = (destino.get(d.prof) or {}).get('h') or 0.0
    nome = (destino.get(d.prof) or {}).get('nome') or d.prof
    diretos = [it for it in comp['itens'] if not it['eh_servico'] and it['secao'] == 'MAO_DE_OBRA'
               and (it['unidade'] or '').strip().lower() in UNIDADE_HORA and profissional(it['descricao'])[0] == d.prof]
    if not diretos:
        raise HTTPException(409, f'{nome} vem de uma composição auxiliar dentro de {comp["codigo"]}. Altere o coeficiente na composição auxiliar.')
    soma = sum(it['qtd'] or 0 for it in diretos)
    alvo = soma + (novo - atual)  # o que vem das auxiliares fica como está; os itens diretos levam a diferença
    if alvo <= 0 or soma <= 0:
        raise HTTPException(409, f'Esse índice fica abaixo do que {nome} já tem nas composições auxiliares. Altere a auxiliar.')
    with proprias.gravando() as c:
        for it in diretos:
            c.execute('UPDATE composicao_propria_item SET qtd = ? WHERE id = ?', (round(it['qtd'] * alvo / soma, 8), it['id']))
        proprias._tocar(c, comp['id'])
    novo_preco = (proprias.preco('servico', i['codigo'], ref) or {}).get('preco')
    with orc_mod.orc() as c:
        ind = _equipe(i['indice_prof']); ind.pop(d.prof, None)  # a composição já tem o índice: sai da simulação
        c.execute('UPDATE item SET indice_prof = ? WHERE id = ?', (json.dumps(ind, ensure_ascii=False) if ind else '', iid))
        if novo_preco is not None:  # este item já sai com o preço novo; os outros orçamentos recebem o aviso de preço desatualizado
            c.execute('UPDATE item SET custo_unit = ? WHERE id = ?', (novo_preco, iid))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (orc_mod.agora(), i['orcamento_id']))
        return orc_mod.calcular(c, i['orcamento_id'])


JORNADA = 8.0  # horas por dia útil, quando o orçamento não informa outra


def obra(o):
    """Tipologia, unidades de repetição e jornada do orçamento."""
    t = o.get('tipologia') or ''
    rep = []
    if t == 'vertical':
        tor, pav, apt = o.get('torres') or 0, o.get('pavimentos') or 0, o.get('aptos_pavimento') or 0
        if tor: rep.append(('torre', 'torres', tor))
        if tor and pav: rep.append(('pavimento', 'pavimentos', tor * pav))
        if tor and pav and apt: rep.append(('apartamento', 'apartamentos', tor * pav * apt))
    elif t in ('loteamento', 'horizontal') and o.get('unidades'):
        rep.append(('lote', 'lotes', o['unidades']) if t == 'loteamento' else ('casa', 'casas', o['unidades']))
    return {'tipologia': t, 'torres': o.get('torres'), 'pavimentos': o.get('pavimentos'), 'aptos_pavimento': o.get('aptos_pavimento'),
            'unidades': o.get('unidades'), 'jornada': o.get('jornada') or JORNADA,
            'repeticao': [{'nome': a, 'plural': b, 'n': n} for a, b, n in rep]}


def _equipe(txt):
    """Equipe do serviço gravada no item: {"pedreiro": 2, "servente": 1}."""
    try:
        d = json.loads(txt) if txt else {}
        return {k: float(v) for k, v in d.items() if v} if isinstance(d, dict) else {}
    except ValueError:
        return {}


def produtividade(i, jornada, fator=1.0):
    """Produtividade de um serviço, em um de dois modos:
    - pelo prazo (padrão): a equipe de cada profissional da composição é (horas dele) / (prazo × jornada), arredondado
      para cima; com a equipe arredondada, o serviço termina quando o mais lento termina (pode sobrar folga);
    - equipe informada: cada profissional leva (horas dele) / (pessoas dele × jornada) dias; o serviço leva o tempo do
      mais lento, e a produção por dia e por hora sai desse tempo.
    Com o resultado, a subdivisão por unidade de repetição (torre, pavimento, apartamento...) é a equipe ÷ nº de unidades."""
    q = i.get('quantidade') or 0
    horas = {k: v * fator for k, v in (i.get('horas') or {}).items() if v}
    h = sum(horas.values())
    j = jornada or JORNADA
    if not q or not h:
        return None
    modo = 'equipe' if i.get('modo_equipe') == 'equipe' else 'prazo'
    r = {'horas': h, 'hu': h / q, 'modo': modo}
    if modo == 'equipe':
        inf = i.get('equipe_inf') or {}
        r['faltam'] = [k for k in horas if not inf.get(k)]
        if r['faltam']:
            return r
        eq = {k: inf[k] for k in horas}
        dias = {k: horas[k] / (eq[k] * j) for k in horas}
        g = max(dias, key=dias.get)
        r.update(equipe=eq, pessoas=sum(eq.values()), dias_prof=dias, gargalo=g, dias_real=dias[g], dias=dias[g],
                 dia=q / dias[g], hora=q / (dias[g] * j))
        return r
    d = i.get('prazo_dias') or 0
    if d:
        exata = {k: v / (d * j) for k, v in horas.items()}
        eq = {k: max(1, math.ceil(v - 1e-9)) for k, v in exata.items()}
        dias = {k: horas[k] / (eq[k] * j) for k in horas}
        g = max(dias, key=dias.get)
        r.update(equipe=eq, equipe_exata=exata, pessoas=sum(eq.values()), dias_prof=dias, gargalo=g,
                 dias_real=dias[g], dias=d, dia=q / d, hora=q / (d * j))
    return r


def subdividir(r, q, repeticao):
    """Por unidade de repetição: quantidade, dias e equipe ÷ nº de unidades (todas as frentes ao mesmo tempo)."""
    if not r or not r.get('equipe'):
        return []
    return [{'nome': x['nome'], 'plural': x['plural'], 'n': x['n'], 'quantidade': q / x['n'], 'dias': r['dias'] / x['n'],
             'equipe': {k: v / x['n'] for k, v in r['equipe'].items()}, 'pessoas': r['pessoas'] / x['n']}
            for x in repeticao if x['n']]


@router.get('/orcamentos/{oid}/mao-de-obra')
def obter(oid: int):
    with orc_mod.orc() as c:
        o = orc_mod.calcular(c, oid)
    return mao_de_obra(o)


@router.get('/orcamentos/{oid}/mao-de-obra.xlsx')
def exportar(oid: int, produtividade: float = Query(100, gt=0, le=300)):
    """Horas do profissional que define cada serviço, por etapa e por unidade, com a produtividade informada.
    Sem prazo nem cronograma: na obra, vários serviços correm ao mesmo tempo."""
    with orc_mod.orc() as c:
        o = orc_mod.calcular(c, oid)
    dados = mao_de_obra(o)
    f = 100 / produtividade
    nomes = {p['chave']: p['nome'] for p in dados['profissionais']}
    br = lambda v: f'{v:,.1f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    wb = Workbook()
    ws = wb.active; ws.title = 'Mão de obra'
    ws['A1'] = f"Mão de obra — {o['nome']}"; ws['A1'].font = Font(bold=True, size=14)
    ws['A2'] = (f'Produtividade de {produtividade:g}% da base. As horas de cada serviço são só as do profissional dele '
                '(pedreiro, pintor, eletricista...), sem somar servente nem ajudante; serviço sem profissional, pelo servente.')
    orc_mod._cab(ws, 4, ['Profissional', 'Horas dos serviços que define'], [44, 18])
    for k, p in enumerate(dados['profissionais'], 5):
        ws.cell(row=k, column=1, value=p['nome'])
        ws.cell(row=k, column=2, value=round(p['horas'] * f, 1)).number_format = '#,##0.0'
    linha = 6 + len(dados['profissionais'])
    if dados.get('acompanham'):
        ws.cell(row=linha, column=1, value='Acompanham, sem entrar na conta (horas na obra)').font = Font(bold=True)
        for p in dados['acompanham']:
            linha += 1
            ws.cell(row=linha, column=1, value=p['nome']); ws.cell(row=linha, column=2, value=round(p['horas_todas'] * f, 1)).number_format = '#,##0.0'
        linha += 2
    if dados['mensais']:
        ws.cell(row=linha, column=1, value='Acompanhamento (em meses, fora da conta)').font = Font(bold=True)
        for p in dados['mensais']:
            linha += 1
            ws.cell(row=linha, column=1, value=p['nome']); ws.cell(row=linha, column=2, value=p['meses']).number_format = '#,##0.00'
        linha += 2
    orc_mod._cab(ws, linha, ['Item', 'Etapa / serviço', 'Horas de quem define', 'Horas por unidade', 'Unidade', 'Quem define'],
                 [10, 70, 16, 14, 10, 50])
    ws.column_dimensions['A'].width = 44
    por_etapa = defaultdict(list)
    for i in dados['itens']:
        por_etapa[i['etapa_id']].append(i)
    for e in dados['etapas']:
        linha += 1
        hp = e.get('horas_prazo') or {}
        quem = max(hp, key=hp.get) if hp else None
        for j, v in enumerate([e['numero'], ('   ' * (e['nivel'] - 1)) + e['titulo'], round(sum(hp.values()) * f, 1), None, None,
                               nomes.get(quem, '')], 1):
            ws.cell(row=linha, column=j, value=v).font = Font(bold=True)
        ws.cell(row=linha, column=3).number_format = '#,##0.0'
        for i in por_etapa[e['id']]:
            linha += 1
            h = sum(i['horas_prazo'].values()) * f
            ws.cell(row=linha, column=1, value=i['numero'])
            ws.cell(row=linha, column=2, value=('   ' * e['nivel']) + (f"BASE PRÓPRIA {i['descricao']}" if i['base'] == 'PROPRIA' else f"{orc_mod._exib(i['base'], i['codigo'])} {i['descricao']}")).alignment = Alignment(wrap_text=True)
            ws.cell(row=linha, column=3, value=round(h, 2)).number_format = '#,##0.00'
            if i['principal'] and i['quantidade']:
                ws.cell(row=linha, column=4, value=round(h / i['quantidade'], 4)).number_format = '0.0000'
                ws.cell(row=linha, column=5, value=f"h/{i['unidade']}")
            outros = ', '.join(f"{nomes.get(k, k)} {br(v * f)} h" for k, v in sorted(i['horas'].items(), key=lambda x: -x[1]) if k != i['principal'])
            ws.cell(row=linha, column=6, value='sem composição: não entra' if i['sem_dados'] else '' if not i['principal'] else
                    nomes.get(i['principal'], i['principal']) + (f' (acompanham, sem somar: {outros})' if outros else ''))
    _aba_produtividade(wb, o, dados, f)
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return StreamingResponse(buf, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                             headers={'Content-Disposition': orc_mod.disposicao(f"produtividade_{o['nome']}.xlsx")})


TIPO_NOME = {'vertical': 'Vertical', 'loteamento': 'Loteamento', 'horizontal': 'Horizontal'}


def _aba_produtividade(wb, o, dados, f):
    """Aba com a produtividade de cada serviço: equipe e prazo informados, produção por dia e por hora e, com as unidades
    de repetição da tipologia, a quantidade e o tempo por torre, pavimento, apartamento, lote ou casa."""
    ob = dados['obra']; j = ob['jornada']
    ws = wb.create_sheet('Produtividade')
    ws['A1'] = f"Produtividade por serviço — {o['nome']}"; ws['A1'].font = Font(bold=True, size=14)
    rep = ob['repeticao']
    tipo = TIPO_NOME.get(ob['tipologia'], 'não informada')
    ws['A2'] = (f"Tipologia: {tipo}" + (': ' + ', '.join(f"{x['n']} {x['plural'] if x['n'] != 1 else x['nome']}" for x in rep) if rep else '') +
                f". Jornada de {j:g} h por dia útil. Pelo prazo: equipe = horas ÷ (prazo × jornada), arredondado para cima. Equipe informada: dias = horas ÷ (pessoas × jornada), o mais lento define. Por unidade: equipe ÷ nº de unidades.")
    nomes = {p['chave']: p['nome'] for p in dados['profissionais'] + dados.get('acompanham', []) + dados['mensais']}
    num = lambda v: f'{v:g}'.replace('.', ',')
    cab = ['Item', 'Serviço', 'Quant.', 'Un.', 'Horas (todos)', 'Índice por profissional (h/un.)', 'Modo', 'Prazo (dias úteis)',
           'Equipe (pessoas)', 'Total de pessoas', 'Produção por dia', 'Produção por hora', 'Termina em (dias, equipe arredondada)', 'Quem mais demora']
    for x in rep:
        cab += [f"Quant. por {x['nome']}", f"Dias por {x['nome']} (equipe toda)", f"Equipe por {x['nome']} (frentes juntas)"]
    orc_mod._cab(ws, 4, cab, [8, 60, 12, 6, 12, 34, 16, 10, 34, 10, 14, 14, 14, 22] + [12, 11, 34] * len(rep))
    linha = 4
    por_etapa = defaultdict(list)
    for i in dados['itens']:
        if sum((i.get('horas') or {}).values()) > 0:
            por_etapa[i['etapa_id']].append(i)
    for e in dados['etapas']:
        if not por_etapa[e['id']]:
            continue
        linha += 1
        ws.cell(row=linha, column=1, value=e['numero']).font = Font(bold=True)
        ws.cell(row=linha, column=2, value=e['titulo']).font = Font(bold=True)
        for i in por_etapa[e['id']]:
            linha += 1
            r = produtividade(i, j, f) or {}
            q = i['quantidade'] or 0
            ind = ', '.join(f"{nomes.get(k, k)} {h * f / q:.4f}".replace('.', ',') + f" h/{i['unidade']}"
                            for k, h in sorted((i.get('horas') or {}).items(), key=lambda x: -x[1])) if q else None
            vals = [i['numero'], i['descricao'], q, i['unidade'], r.get('horas'), ind,
                    'equipe informada' if r.get('modo') == 'equipe' else 'pelo prazo', r.get('dias'),
                    ', '.join(f"{nomes.get(k, k)} {v}" for k, v in (r.get('equipe') or {}).items()) or None, r.get('pessoas'),
                    r.get('dia'), r.get('hora'), r.get('dias_real'), nomes.get(r.get('gargalo'), r.get('gargalo'))]
            for x in subdividir(r, q, rep) or [{'quantidade': q / x['n'] if x['n'] else None, 'dias': None, 'equipe': {}} for x in rep]:
                vals += [x['quantidade'], x['dias'],
                         ', '.join(f"{nomes.get(k, k)} {num(round(v, 2))}" for k, v in x['equipe'].items()) or None]
            for k, v in enumerate(vals, 1):
                cel = ws.cell(row=linha, column=k, value=round(v, 4) if isinstance(v, float) else v)
                if k == 2: cel.alignment = Alignment(wrap_text=True, vertical='top')
                elif isinstance(v, float): cel.number_format = '#,##0.00'
    ws.freeze_panes = 'C5'
