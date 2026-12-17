"""Composições e insumos próprios da empresa.

Uma composição própria é uma lista de itens com coeficiente. Cada item é um insumo ou uma composição de qualquer base
(ORSE, SINAPI, SICRO) ou próprio. O preço não fica gravado: é calculado na hora, com a data-base escolhida para cada
base. Trocar o mês da SINAPI atualiza todas as composições próprias que usam itens dela.

Códigos: composição própria P0001, P0002...; insumo próprio I0001, I0002... (base "PROPRIA").
"""
import difflib
import json
import contextvars
import re
import threading
import unicodedata
from contextlib import contextmanager
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import banco_orc
import orcamento as orc_mod

router = APIRouter(prefix='/api')
BASE = 'PROPRIA'
BASES_OFICIAIS = ('ORSE', 'SINAPI', 'SICRO')
SECAO_DO_TIPO = {'MATERIAIS': 'MATERIAL', 'MATERIAL': 'MATERIAL', 'PESSOAL': 'MAO_DE_OBRA', 'MÃO DE OBRA': 'MAO_DE_OBRA', 'MAO_DE_OBRA': 'MAO_DE_OBRA',
                 'EQUIPAMENTOS': 'EQUIPAMENTO', 'EQUIPAMENTO': 'EQUIPAMENTO', 'SERVIÇOS DE TERCEIROS': 'SERVICO_TERCEIRO', 'SERVICO_TERCEIRO': 'SERVICO_TERCEIRO'}
PARTE = {'MAO_DE_OBRA': 'mo', 'MATERIAL': 'mat', 'EQUIPAMENTO': 'equip', 'SERVICO_TERCEIRO': 'terc'}
TIPOS_INSUMO = ('MATERIAL', 'MAO_DE_OBRA', 'EQUIPAMENTO', 'SERVICO_TERCEIRO')


def orc():
    return orc_mod.orc()


def cod_comp(i):
    return f'P{i:04d}'


def cod_ins(i):
    return f'I{i:04d}'


def id_de(codigo, letra):
    m = re.fullmatch(fr'{letra}0*(\d+)', (codigo or '').upper())
    if not m:
        raise HTTPException(404, f'Código próprio inválido: {codigo}.')
    return int(m.group(1))


def sem_acento(t):
    return ''.join(ch for ch in unicodedata.normalize('NFD', (t or '').lower()) if unicodedata.category(ch) != 'Mn')


def ler_refs(refs: str):
    return dict(x.split(':', 1) for x in (refs or '').split(',') if ':' in x)


# ---------- acervo em memória ----------
# As composições e os insumos próprios mudam pouco e são lidos o tempo todo (a busca os consulta a cada letra digitada,
# o orçamento a cada cálculo). Em vez de ir ao banco a cada leitura, o servidor guarda uma cópia e a descarta sempre
# que algo é gravado (`gravando`). Junto ficam os cálculos já feitos para cada combinação de meses.
_ACERVO = None
_TRAVA = threading.RLock()
NOME_PADRAO = 'Base própria'


def num_sienge(origem):
    """Número do código do SIENGE ("123", "SE:123", "123#detalhe"); None se o código não for um número."""
    m = re.match(r'(?:SE:)?0*(\d{1,7})(?:#|$)', origem or '')
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def numerar(c):
    """Dá número aos itens que ainda não têm, dentro da sua base: primeiro os do SIENGE (o número do código, se estiver
    livre na base), depois os outros, na ordem em que foram criados, a partir do maior número da base."""
    for tabela in ('insumo_proprio', 'composicao_propria'):
        if not c.execute(f'SELECT 1 FROM {tabela} WHERE numero IS NULL LIMIT 1').fetchone():
            continue  # o caso comum: só leitura, sem travar o banco
        linhas = [dict(r) for r in c.execute(f'SELECT id, base_id, codigo_origem, numero FROM {tabela} ORDER BY id').fetchall()]
        usados, novos = {}, []
        for x in linhas:
            usados.setdefault(x['base_id'] or 1, set())
            if x['numero']:
                usados[x['base_id'] or 1].add(x['numero'])
        pend = [x for x in linhas if not x['numero']]
        for x in pend:
            n, u = num_sienge(x['codigo_origem']), usados[x['base_id'] or 1]
            if n and n not in u:
                u.add(n); x['numero'] = n; novos.append(x)
        for x in pend:
            if not x['numero']:
                u = usados[x['base_id'] or 1]
                x['numero'] = max(u, default=0) + 1; u.add(x['numero']); novos.append(x)
        for x in novos:
            c.execute(f'UPDATE {tabela} SET numero = ? WHERE id = ?', (x['numero'], x['id']))


def _chave(t):
    t = unicodedata.normalize('NFKD', str(t or '')).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '', t)


def _tem_detalhe(descricao, det):
    """A descrição já traz o detalhe do SIENGE? Compara sem acento, espaço nem pontuação e aceita pequenas
    diferenças de escrita (m² x m, 3.4 x 3,4): o detalhe gravado na referência perde esses sinais."""
    d, k = _chave(descricao), _chave(det)
    if not k or k in d:
        return True
    partes = re.split(r'/\s*detalhe\s*:', descricao or '', flags=re.I)
    trecho = _chave(partes[-1]) if len(partes) > 1 else ''
    if trecho and difflib.SequenceMatcher(None, trecho, k).ratio() >= 0.8:
        return True
    m = difflib.SequenceMatcher(None, d, k, autojunk=False).find_longest_match(0, len(d), 0, len(k))
    return m.size >= 0.85 * len(k)


def transcrever_detalhes(c):
    """Insumo do SIENGE com variação (código#detalhe): o detalhe tem de estar na descrição, já que a tela não mostra
    mais a referência do SIENGE. Quando falta, entra no fim como " / Detalhe: ...".
    Também desfaz a transcrição repetida: se o fim " / Detalhe: XXXX" foi acrescentado por aqui e o resto da
    descrição já trazia o mesmo detalhe (escrito de outro jeito), o acréscimo sai."""
    linhas = c.execute("SELECT id, descricao, codigo_origem FROM insumo_proprio WHERE codigo_origem LIKE '%#%'").fetchall()
    for r in linhas:
        det = str(r['codigo_origem']).split('#', 1)[1].strip()
        desc = str(r['descricao'] or '')
        if not det:
            continue
        sufixo = f' / Detalhe: {det.upper()}'
        if desc.endswith(sufixo) and _tem_detalhe(desc[:-len(sufixo)], det):
            c.execute('UPDATE insumo_proprio SET descricao = ? WHERE id = ?', (desc[:-len(sufixo)], r['id']))
            continue
        if _tem_detalhe(desc, det):
            continue
        c.execute('UPDATE insumo_proprio SET descricao = ? WHERE id = ?', (f"{desc}{sufixo}"[:400], r['id']))


def exib_comp(cp):
    return f"P{cp['numero']:04d}" if cp.get('numero') else cod_comp(cp['id'])


def exib_ins(i):
    return f"I{i['numero']:04d}" if i.get('numero') else cod_ins(i['id'])


def exibir(codigo):
    """Código que a tela mostra para um item próprio (o número dentro da base), a partir do código interno."""
    a = acervo()
    try:
        if (codigo or '').upper().startswith('P'):
            x = a['comps'].get(id_de(codigo, 'P')); return exib_comp(x) if x else codigo
        x = a['insumos'].get(id_de(codigo, 'I')); return exib_ins(x) if x else codigo
    except HTTPException:
        return codigo


def mapa_codigos():
    """Código interno -> [código mostrado, nome da base], de todos os itens próprios."""
    a = acervo()
    return {**{cod_comp(i): [exib_comp(x), nome_da_base(x.get('base_id'))] for i, x in a['comps'].items()},
            **{cod_ins(i): [exib_ins(x), nome_da_base(x.get('base_id'))] for i, x in a['insumos'].items()}}


def acervo():
    global _ACERVO
    a = _ACERVO
    if a is None:
        with _TRAVA:
            if _ACERVO is None:
                try:
                    with orc() as c:
                        numerar(c)
                        transcrever_detalhes(c)
                except Exception:  # noqa: BLE001  (banco ocupado: numera na próxima leitura; a tela mostra o código interno)
                    pass
                with orc() as c:
                    comps = {r['id']: dict(r) for r in c.execute('SELECT * FROM composicao_propria').fetchall()}
                    itens = {}
                    for r in c.execute('SELECT * FROM composicao_propria_item ORDER BY composicao_id, ordem, id').fetchall():
                        itens.setdefault(r['composicao_id'], []).append(dict(r))
                    insumos = {r['id']: dict(r) for r in c.execute('SELECT * FROM insumo_proprio').fetchall()}
                    bases = {r['id']: dict(r) for r in c.execute('SELECT * FROM base_propria ORDER BY id').fetchall()}
                import encargos_proprios
                enc = encargos_proprios.totais()
                if not bases:
                    bases = {1: {'id': 1, 'nome': NOME_PADRAO, 'descricao': ''}}
                _ACERVO = {'comps': comps, 'itens': itens, 'insumos': insumos, 'calcs': {}, 'bases': bases, 'encargos': enc,
                           'nome': bases[min(bases)]['nome']}
            a = _ACERVO
    return a


def nome_da_base(base_id):
    b = acervo()['bases'].get(base_id or 1)
    return b['nome'] if b else NOME_PADRAO


def base_do_codigo(codigo):
    """Nome da base própria de um item (P0001 ou I0001)."""
    a = acervo()
    try:
        x = a['comps'].get(id_de(codigo, 'P')) if (codigo or '').upper().startswith('P') else a['insumos'].get(id_de(codigo, 'I'))
    except HTTPException:
        return NOME_PADRAO
    return nome_da_base(x and x.get('base_id'))


def invalidar():
    global _ACERVO
    _ACERVO = None


@contextmanager
def gravando():
    """Conexão para gravar: ao terminar (com sucesso ou não), a cópia em memória é descartada."""
    try:
        with orc() as c:
            yield c
            transcrever_detalhes(c)
            numerar(c)  # itens novos ganham o número na mesma gravação (sem precisar de outra conexão depois)
            seguir_encargos_da_base(c)  # composições novas de uma base ligada a encargos já entram ligadas
    finally:
        invalidar()


def seguir_encargos_da_base(c):
    """Composições de uma base própria ligada a uma base de encargos usam os encargos dela (o tipo, horista ou mensalista, é de cada uma)."""
    for b in c.execute('SELECT id, encargo_base_id FROM base_propria WHERE encargo_base_id IS NOT NULL').fetchall():
        c.execute("""UPDATE composicao_propria SET encargos_modo = 'empresa', encargo_base_id = ?
            WHERE base_id = ? AND (encargos_modo IS NULL OR encargos_modo != 'empresa' OR encargo_base_id IS NULL OR encargo_base_id != ?)""",
                  (b['encargo_base_id'], b['id'], b['encargo_base_id']))


def calculo_guardado(refs: dict):
    """Cálculo reaproveitado entre pedidos, para a mesma combinação de meses, enquanto nada for gravado."""
    a = acervo()
    k = tuple(sorted((refs or {}).items()))
    calc = a['calcs'].get(k)
    if calc is None:
        if len(a['calcs']) > 24:
            a['calcs'].clear()
        calc = a['calcs'][k] = Calculo(None, dict(refs or {}), a)
    return calc


# ---------- preço de cada item ----------
class Calculo:
    """Calcula composições próprias com a data-base de cada base. Guarda o que já calculou e impede ciclos.
    Com conexão `c`, lê o banco na hora (usado logo depois de gravar); sem ela, lê o acervo em memória."""

    def __init__(self, c, refs: dict, dados=None):
        self.c, self.refs, self.memo, self.pilha, self.memo_oficial = c, refs, {}, set(), {}
        self.dados = dados if c is None else None
        if c is None and dados is None:
            self.dados = acervo()
        self.trava = threading.RLock()
        with orc_mod._base_conn() as b:
            self.ultimos = orc_mod.ultimo_por_base(b)

    def mes(self, base):
        with orc_mod._base_conn() as b:
            return orc_mod.mes_para_base(b, base, self.refs.get(base) or self.ultimos.get(base))

    def oficial(self, tipo, base, codigo):
        """Preço e divisão do custo de um item oficial no mês escolhido para a base."""
        k = (tipo, base, codigo)
        if k not in self.memo_oficial:
            self.memo_oficial[k] = self._oficial(tipo, base, codigo)
        return self.memo_oficial[k]

    def _oficial(self, tipo, base, codigo):
        mes = self.mes(base)
        p = orc_mod.preco_na_base(tipo, base, codigo, mes)
        if not p:
            return None
        with orc_mod._base_conn() as b:
            r = b.execute('''SELECT categoria, pct_mo, pct_mat, pct_equip, pct_terc, tem_composicao FROM item_busca
                WHERE tipo = ? AND base = ? AND codigo = ? AND referencia = ?''', (tipo, base, p['codigo'], p['referencia'])).fetchone()
        if tipo == 'insumo':
            secao = SECAO_DO_TIPO.get((r['categoria'] if r else '') or '', 'MATERIAL')
            div = {PARTE[secao]: 1.0}
        else:
            secao = 'SERVICO_AUXILIAR'
            div = {'mo': (r['pct_mo'] or 0), 'mat': (r['pct_mat'] or 0), 'equip': (r['pct_equip'] or 0), 'terc': (r['pct_terc'] or 0)} if r and r['pct_mo'] is not None else {'mat': 1.0}
        return {'codigo': p['codigo'], 'descricao': p['descricao'], 'unidade': p['unidade'], 'preco': p['preco'], 'referencia': p['referencia'],
                'compl': orc_mod.complementares(tipo, base, p['codigo'], p['referencia'], p['descricao'], p['preco']) if p['preco'] is not None else 0.0,
                'es': encargo_social_embutido(tipo, base, p['codigo'], p['referencia'], p['descricao'], p['preco'], secao),
                'secao': secao, 'div': div, 'tem_composicao': bool(r and r['tem_composicao']) if tipo == 'servico' else False}

    def insumo_proprio(self, codigo):
        iid = id_de(codigo, 'I')
        i = self.dados['insumos'].get(iid) if self.c is None else self.c.execute('SELECT * FROM insumo_proprio WHERE id = ?', (iid,)).fetchone()
        if not i:
            return None
        secao = i['tipo'] if i['tipo'] in TIPOS_INSUMO else 'MATERIAL'
        return {'codigo': cod_ins(i['id']), 'descricao': i['descricao'], 'unidade': i['unidade'], 'preco': i['preco'], 'referencia': i['data_preco'] or None,
                'secao': secao, 'div': {PARTE[secao]: 1.0}, 'tem_composicao': False, 'es': 0.0}

    def composicao(self, codigo):
        """Composição própria inteira: itens com preço, total e divisão do custo."""
        cid = id_de(codigo, 'P')
        r = self.memo.get(cid)
        if r is not None:
            return r
        with self.trava:  # o mesmo cálculo pode servir a vários pedidos ao mesmo tempo
            if cid in self.memo:
                return self.memo[cid]
            if cid in self.pilha:
                raise HTTPException(422, f'{cod_comp(cid)} usa a si mesma (direta ou indiretamente).')
            cp = self.dados['comps'].get(cid) if self.c is None else self.c.execute('SELECT * FROM composicao_propria WHERE id = ?', (cid,)).fetchone()
            if not cp:
                raise HTTPException(404, f'A composição própria {codigo} não existe.')
            self.pilha.add(cid)
            try:
                return self._montar(cid, dict(cp))
            finally:
                self.pilha.discard(cid)

    def _itens(self, cid):
        if self.c is None:
            return self.dados['itens'].get(cid, [])
        return self.c.execute('SELECT * FROM composicao_propria_item WHERE composicao_id = ? ORDER BY ordem, id', (cid,)).fetchall()

    def _montar(self, cid, cp):
        itens, total, div, faltam = [], 0.0, {'mo': 0.0, 'mat': 0.0, 'equip': 0.0, 'terc': 0.0}, 0
        compl = 0.0  # encargos complementares embutidos nos itens oficiais
        es = 0.0  # encargos sociais embutidos na mão de obra dos itens
        for it in self._itens(cid):
            if it['base'] == BASE:
                if it['tipo'] == 'servico':
                    sub = self.composicao(it['codigo'])
                    d = {'codigo': sub['codigo'], 'descricao': sub['descricao'], 'unidade': sub['unidade'], 'preco': sub['custo_total'],
                         'referencia': None, 'secao': 'SERVICO_AUXILIAR', 'tem_composicao': True, 'compl': sub['compl'], 'es': sub['es'],
                         'div': {k: (sub['divisao'][k] if sub['custo_total'] else 0) for k in div}}
                else:
                    d = self.insumo_proprio(it['codigo'])
            else:
                d = self.oficial(it['tipo'], it['base'], it['codigo'])
            preco = d['preco'] if d else None
            custo = round(it['qtd'] * preco, 4) if preco is not None else None
            if custo is None:
                faltam += 1
            else:
                total += custo
                compl += it['qtd'] * (d.get('compl') or 0.0)
                es += it['qtd'] * (d.get('es') or 0.0)
                for k, v in (d['div'] or {}).items():
                    div[k] += custo * v
            itens.append({'id': it['id'], 'ordem': it['ordem'], 'tipo': it['tipo'], 'base': it['base'], 'codigo': d['codigo'] if d else it['codigo'],
                          'eh_servico': int(it['tipo'] == 'servico'), 'secao': d['secao'] if d else ('SERVICO_AUXILIAR' if it['tipo'] == 'servico' else 'MATERIAL'),
                          'descricao': d['descricao'] if d else (it['descricao'] or '') + ' — não encontrado na data-base escolhida',
                          'unidade': d['unidade'] if d else it['unidade'], 'qtd': it['qtd'], 'custo_unit': preco, 'custo_total': custo,
                          'referencia': d['referencia'] if d else None, 'tem_composicao': bool(d and d['tem_composicao'])})
        total = round(total, 4)  # 4 casas, como os sistemas de onde as composições são importadas (SIENGE)
        composto, tipo_preco = total, (cp.get('tipo_preco') or 'composto')
        enc = encargos_da_empresa(cp, div, es, compl) if tipo_preco != 'informado' else None
        if enc:  # os encargos das bases saem e entram os da empresa
            div, total = enc.pop('div'), enc['custo']
            es, compl = enc['aplicado'], 0.0
        if tipo_preco == 'informado':
            # preço da proposta, por grupo de insumo: vale ele, e não a soma dos itens
            div = {k: float(cp.get(f'preco_inf_{k}') or 0.0) for k in div}
            total = round(sum(div.values()), 4)
            faltam, compl, es = 0, 0.0, 0.0
        fr = {k: (v / total if total else 0) for k, v in div.items()}
        r = {'base': BASE, 'codigo': cod_comp(cid), 'id': cid, 'descricao': cp['descricao'], 'unidade': cp['unidade'], 'grupo': cp['grupo'] or 'Composições próprias',
             'subgrupo': '', 'observacoes': cp['observacoes'] or '', 'modelo': 'PROPRIA', 'prod_equipe': None, 'encargo_social': None, 'referencia': None,
             'custo_total': total, 'compl': round(compl, 4), 'custo_mao_de_obra': round(div['mo'], 4), 'custo_encargo_social': 0.0, 'custo_material': round(div['mat'], 4),
             'custo_equipamento': round(div['equip'], 4), 'custo_servico_terceiro': round(div['terc'], 4), 'divisao': fr,
             'itens_sem_preco': faltam, 'itens': itens, 'origem_base': cp['origem_base'] or '', 'origem_codigo': cp['origem_codigo'] or '',
             'atualizado_em': cp['atualizado_em'], 'fonte': 'PROPRIA', 'base_id': cp.get('base_id') or 1,
             'base_nome': nome_da_base(cp.get('base_id')), 'codigo_exib': exib_comp(dict(cp)), 'codigo_origem': cp.get('codigo_origem') or '',
             'tipo_preco': tipo_preco, 'preco_composto': composto, 'proposta': cp.get('proposta') or '', 'data_proposta': cp.get('data_proposta') or '',
             'preco_informado': {k: float(cp.get(f'preco_inf_{k}') or 0.0) for k in ('mo', 'mat', 'equip', 'terc')},
             'es': round(es, 4), 'encargos_modo': 'empresa' if enc else 'base', 'encargos': enc,
             'encargo_social_emp': cp.get('encargo_social_emp'), 'encargos_extra': ler_extras(cp.get('encargos_extra')),
             'encargo_base_id': cp.get('encargo_base_id'), 'encargo_base_tipo': cp.get('encargo_base_tipo') or 'horista'}
        self.memo[cid] = r
        return r


# ---------- encargos ----------
# As bases embutem encargos no preço: a ORSE soma o encargo social à parte na composição; a SINAPI já traz a mão de obra
# com ele (o % vem na composição e no mês); o SICRO não informa o % (fica como está). Os complementares (alimentação,
# transporte, EPI, ferramentas) vêm como itens. Com "encargos da empresa", a composição tira os das bases e aplica os da empresa.
_ES_MEMO = {}


def encargo_social_embutido(tipo, base, codigo, ref, descricao, preco, secao):
    """R$ de encargo social embutido no preço unitário de um item oficial (0 se a base não informa)."""
    if not preco or base not in ('ORSE', 'SINAPI'):
        return 0.0
    k = (tipo, base, codigo, ref)
    if k in _ES_MEMO:
        return _ES_MEMO[k] * preco
    f = 0.0
    with orc_mod._base_conn() as b:
        if tipo == 'servico':
            r = b.execute('''SELECT encargo_social, custo_mao_de_obra, custo_encargo_social, custo_total FROM composicao
                WHERE base = ? AND codigo = ? AND referencia = ?''', (base, codigo, ref)).fetchone()
            if r and r['custo_total']:
                if (r['custo_encargo_social'] or 0) > 0:  # ORSE: encargo social à parte
                    f = r['custo_encargo_social'] / r['custo_total']
                elif r['encargo_social'] and (r['custo_mao_de_obra'] or 0) > 0:  # SINAPI: dentro da mão de obra
                    f = r['custo_mao_de_obra'] * r['encargo_social'] / (100 + r['encargo_social']) / r['custo_total']
        elif base == 'SINAPI' and secao == 'MAO_DE_OBRA':  # o insumo de mão de obra da SINAPI já vem com encargo social
            r = b.execute('SELECT encargo_social_horista, encargo_social_mensalista FROM referencia WHERE id = ?', (ref,)).fetchone()
            pct = r and (r['encargo_social_mensalista'] if 'mensalista' in (descricao or '').lower() else r['encargo_social_horista'])
            if pct:
                f = pct / (100 + pct)
    _ES_MEMO[k] = f
    return f * preco


def ler_extras(txt):
    try:
        l = json.loads(txt) if txt else []
    except ValueError:
        return []
    return [{'descricao': str(x.get('descricao') or ''), 'tipo': 'valor' if x.get('tipo') == 'valor' else 'pct', 'valor': float(x.get('valor') or 0)}
            for x in l if isinstance(x, dict)]


def encargos_da_empresa(cp, div, es_bases, compl_bases):
    """Com encargos da empresa: tira da composição os encargos das bases e aplica o % de encargo social e os
    encargos que a empresa informou. Devolve None quando a composição usa os encargos como vêm nas bases."""
    if (cp.get('encargos_modo') or 'base') != 'empresa':
        return None
    d = dict(div)
    tirar_es, tirar_compl = min(es_bases, d['mo']), min(compl_bases, d['mat'])  # as bases lançam os complementares como material
    d['mo'] -= tirar_es
    d['mat'] -= tirar_compl
    resto = min(max(compl_bases - tirar_compl, 0.0), d['mo'])  # o que a base não lançou como material sai da mão de obra
    d['mo'] -= resto
    tirar_compl += resto
    mo = d['mo']  # mão de obra sem encargos
    pct = float(cp.get('encargo_social_emp') or 0)
    base_enc = None
    if cp.get('encargo_base_id'):  # o % vem de uma base de encargos da empresa (acompanha as mudanças nela)
        b = acervo()['encargos'].get(cp['encargo_base_id'])
        if b:
            tipo = 'mensalista' if cp.get('encargo_base_tipo') == 'mensalista' else 'horista'
            pct, base_enc = b[tipo], {'id': cp['encargo_base_id'], 'nome': b['nome'], 'tipo': tipo}
    social = mo * pct / 100
    extras = [dict(x, custo=round(mo * x['valor'] / 100 if x['tipo'] == 'pct' else x['valor'], 4)) for x in ler_extras(cp.get('encargos_extra'))]
    aplicado = social + sum(x['custo'] for x in extras)
    d['mo'] += aplicado  # os encargos da empresa entram na mão de obra
    soma = sum(div.values())
    return {'div': d, 'custo': round(sum(d.values()), 4), 'soma_itens': round(soma, 4), 'tirado_social': round(tirar_es, 4),
            'tirado_compl': round(tirar_compl, 4), 'sem_encargos': round(soma - tirar_es - tirar_compl, 4), 'mo_sem_encargos': round(mo, 4),
            'pct_social': pct, 'social': round(social, 4), 'extras': extras, 'aplicado': round(aplicado, 4), 'base_encargos': base_enc}


def datas_usadas(calc, comp):
    """Mês de cada base que entrou no cálculo (para mostrar na ficha)."""
    out = {}
    for it in comp['itens']:
        if it['base'] in BASES_OFICIAIS and it['referencia']:
            out.setdefault(it['base'], set()).add(it['referencia'])
    return {b: sorted(v) for b, v in out.items()}


# ---------- usado pela consulta e pelo orçamento ----------
def ficha_composicao(codigo, refs: str = ''):
    calc = calculo_guardado(ler_refs(refs))
    comp = dict(calc.composicao(codigo))  # cópia: o cálculo guardado não é alterado
    comp['datas'] = datas_usadas(calc, comp)
    if comp['origem_base'] in BASES_OFICIAIS and comp['origem_codigo']:
        o = calc.oficial('servico', comp['origem_base'], comp['origem_codigo'])
        comp['origem'] = o and {'base': comp['origem_base'], 'codigo': o['codigo'], 'descricao': o['descricao'], 'custo': o['preco'], 'referencia': o['referencia']}
    comp['usada_em'] = sum(1 for itens in acervo()['itens'].values()
                           if any(it['base'] == BASE and it['tipo'] == 'servico' and it['codigo'] == comp['codigo'] for it in itens))
    return comp


def ficha_insumo(codigo):
    with orc() as c:
        i = c.execute('SELECT * FROM insumo_proprio WHERE id = ?', (id_de(codigo, 'I'),)).fetchone()
        if not i:
            raise HTTPException(404, f'O insumo próprio {codigo} não existe.')
        usos = c.execute("""SELECT DISTINCT cp.id, cp.descricao, cp.unidade, it.qtd FROM composicao_propria_item it
            JOIN composicao_propria cp ON cp.id = it.composicao_id WHERE it.base = ? AND it.tipo = 'insumo' AND it.codigo = ?""",
                         (BASE, cod_ins(i['id']))).fetchall()
        return {'base': BASE, 'codigo': cod_ins(i['id']), 'descricao': i['descricao'], 'unidade': i['unidade'], 'preco': i['preco'],
                'tipo': i['tipo'], 'categoria': i['tipo'], 'grupo': i['grupo'] or 'Insumos próprios', 'marcador': '', 'referencia': None,
                'data_preco': i['data_preco'] or '', 'fonte': i['fonte'] or '', 'usado_em': len(usos),
                'base_id': i['base_id'] or 1, 'base_nome': nome_da_base(i['base_id']), 'codigo_exib': exib_ins(dict(i)), 'codigo_origem': i['codigo_origem'] or '',
                'usos': [{'base': BASE, 'codigo': cod_comp(u['id']), 'descricao': u['descricao'], 'unidade': u['unidade'], 'qtd': u['qtd'],
                          'custo_total': (u['qtd'] * i['preco']) if i['preco'] is not None else None, 'preco_composicao': None} for u in usos]}


# ---------- uma sessão de cálculo por pedido ----------
# O orçamento pergunta preço, divisão e encargos de cada item próprio. Sem sessão, cada pergunta abria uma conexão e
# recalculava a composição inteira; com ela, tudo o que já foi calculado no mesmo pedido é reaproveitado.
_SESSAO = contextvars.ContextVar('sessao_proprias', default=None)


@contextmanager
def sessao(c):
    if _SESSAO.get() is not None:
        yield
        return
    marca = _SESSAO.set({'c': c, 'calcs': {}})
    try:
        yield
    finally:
        _SESSAO.reset(marca)


def _refs_do_mes(ref):
    if not ref:
        return {}
    with orc_mod._base_conn() as b:
        return {base: orc_mod.mes_para_base(b, base, ref) for base in BASES_OFICIAIS}


@contextmanager
def _calculo(ref):
    yield calculo_guardado(_refs_do_mes(ref))


def preco(tipo, codigo, ref=None):
    """Preço de um item próprio para o orçamento: cada base no mês do orçamento (ou o mais próximo dela)."""
    with _calculo(ref) as calc:
        if tipo == 'servico':
            comp = calc.composicao(codigo)
            return {'codigo': comp['codigo'], 'descricao': comp['descricao'], 'unidade': comp['unidade'],
                    'preco': comp['custo_total'] if comp['itens'] and not comp['itens_sem_preco'] else (comp['custo_total'] or None), 'referencia': ref}
        i = calc.insumo_proprio(codigo)
        return i and {'codigo': i['codigo'], 'descricao': i['descricao'], 'unidade': i['unidade'], 'preco': i['preco'], 'referencia': ref}


def complementares(tipo, codigo, ref=None):
    """Encargos complementares embutidos no custo de uma composição própria (vêm dos itens oficiais que ela usa)."""
    if tipo != 'servico':
        return 0.0
    with _calculo(ref) as calc:
        return calc.composicao(codigo)['compl']


def divisao(tipo, codigo, ref=None):
    """Divisão do custo (frações) de um item próprio, para o orçamento."""
    with _calculo(ref) as calc:
        try:
            if tipo == 'servico':
                return calc.composicao(codigo)['divisao']
            i = calc.insumo_proprio(codigo)
            return i['div'] if i else {'mat': 1.0}
        except HTTPException:
            return {'mat': 1.0}


def buscar(q: str, tipo: str, refs: str, limite: int = 40, base_id=None):
    """Itens próprios que batem com o texto (todas as palavras, sem acento), no formato dos resultados da busca."""
    termos = [t for t in re.findall(r'[a-z0-9]+', sem_acento(q))]
    out = []
    a = acervo()
    # base_id: uma base, ou um conjunto delas (as bases vigentes de um orçamento)
    ids = set(base_id) if isinstance(base_id, (set, list, tuple)) else ({base_id} if base_id else None)
    if not a['comps'] and not a['insumos']:
        return out
    if True:
        calc = calculo_guardado(ler_refs(refs))
        if tipo in ('todos', 'servico'):
            for cp in sorted(a['comps'].values(), key=lambda x: x['descricao']):
                if ids is not None and (cp.get('base_id') or 1) not in ids:
                    continue
                alvo = sem_acento(f"{cp['descricao']} {exib_comp(cp)} {cod_comp(cp['id'])} {cp.get('codigo_origem') or ''}")
                if all(t in alvo for t in termos):
                    try:
                        comp = calc.composicao(cod_comp(cp['id']))
                    except HTTPException:
                        continue
                    d = comp['divisao']
                    out.append({'tipo': 'servico', 'base': BASE, 'codigo': comp['codigo'], 'descricao': cp['descricao'], 'unidade': cp['unidade'],
                                'preco': comp['custo_total'], 'categoria': 'COMPOSIÇÃO PRÓPRIA', 'grupo': cp['grupo'] or 'Composições próprias',
                                'tem_composicao': 1, 'usos': 0, 'pct_mo': d['mo'], 'pct_mat': d['mat'], 'pct_equip': d['equip'], 'pct_terc': d['terc'],
                                'referencia': None, 'trecho': None, 'base_nome': nome_da_base(cp.get('base_id')), 'codigo_exib': exib_comp(dict(cp)), 'codigo_origem': cp.get('codigo_origem') or ''})
        if tipo in ('todos', 'insumo'):
            for i in sorted(a['insumos'].values(), key=lambda x: x['descricao']):
                if ids is not None and (i.get('base_id') or 1) not in ids:
                    continue
                if all(t in sem_acento(f"{i['descricao']} {exib_ins(i)} {cod_ins(i['id'])} {i.get('codigo_origem') or ''}") for t in termos):
                    out.append({'tipo': 'insumo', 'base': BASE, 'codigo': cod_ins(i['id']), 'descricao': i['descricao'], 'unidade': i['unidade'],
                                'preco': i['preco'], 'categoria': i['tipo'], 'grupo': i.get('grupo') or 'Insumos próprios', 'tem_composicao': 0, 'usos': 0,
                                'pct_mo': None, 'pct_mat': None, 'pct_equip': None, 'pct_terc': None, 'referencia': None, 'trecho': None,
                                'base_nome': nome_da_base(i.get('base_id')), 'codigo_exib': exib_ins(dict(i)), 'codigo_origem': i.get('codigo_origem') or ''})
    return out[:limite]


# ---------- rotas ----------
class NovoInsumo(BaseModel):
    descricao: str = Field(min_length=1, max_length=400)
    unidade: str = Field(min_length=1, max_length=20)
    tipo: Literal['MATERIAL', 'MAO_DE_OBRA', 'EQUIPAMENTO', 'SERVICO_TERCEIRO'] = 'MATERIAL'
    preco: Optional[float] = Field(None, ge=0)
    data_preco: str = ''
    fonte: str = Field('', max_length=400)
    base_id: int = 1


class EdicaoInsumo(BaseModel):
    descricao: Optional[str] = Field(None, min_length=1, max_length=400)
    unidade: Optional[str] = Field(None, min_length=1, max_length=20)
    tipo: Optional[Literal['MATERIAL', 'MAO_DE_OBRA', 'EQUIPAMENTO', 'SERVICO_TERCEIRO']] = None
    preco: Optional[float] = Field(None, ge=0)
    data_preco: Optional[str] = None
    fonte: Optional[str] = Field(None, max_length=400)
    base_id: Optional[int] = None


class NovaComposicao(BaseModel):
    descricao: str = Field(min_length=1, max_length=400)
    unidade: str = Field(min_length=1, max_length=20)
    grupo: str = Field('', max_length=120)
    observacoes: str = Field('', max_length=2000)
    base_id: int = 1


class EncargoExtra(BaseModel):
    descricao: str = Field('', max_length=120)
    tipo: Literal['pct', 'valor'] = 'pct'  # % sobre a mão de obra sem encargos, ou R$ por unidade da composição
    valor: float = Field(0, ge=0, le=100000)


class EdicaoComposicao(BaseModel):
    descricao: Optional[str] = Field(None, min_length=1, max_length=400)
    unidade: Optional[str] = Field(None, min_length=1, max_length=20)
    grupo: Optional[str] = Field(None, max_length=120)
    observacoes: Optional[str] = Field(None, max_length=2000)
    base_id: Optional[int] = None  # mudar a composição de base
    tipo_preco: Optional[Literal['composto', 'informado']] = None
    preco_inf_mo: Optional[float] = Field(None, ge=0)
    preco_inf_mat: Optional[float] = Field(None, ge=0)
    preco_inf_equip: Optional[float] = Field(None, ge=0)
    preco_inf_terc: Optional[float] = Field(None, ge=0)
    proposta: Optional[str] = Field(None, max_length=200)
    data_proposta: Optional[str] = Field(None, max_length=10)
    encargos_modo: Optional[Literal['base', 'empresa']] = None
    encargo_social_emp: Optional[float] = Field(None, ge=0, le=500)
    encargos_extra: Optional[list[EncargoExtra]] = Field(None, max_length=30)
    encargo_base_id: Optional[int] = Field(None, ge=0)  # 0 = sem base (vale o % digitado)
    encargo_base_tipo: Optional[Literal['horista', 'mensalista']] = None


class NovoItem(BaseModel):
    tipo: Literal['servico', 'insumo']
    base: Literal['ORSE', 'SINAPI', 'SICRO', 'PROPRIA']
    codigo: str = Field(min_length=1, max_length=20)
    qtd: float = Field(1.0, ge=0)


class EdicaoItem(BaseModel):
    qtd: float = Field(ge=0)


@router.get('/proprias')
def listar(refs: str = '', base_id: Optional[int] = None):
    a = acervo()
    if True:
        calc = calculo_guardado(ler_refs(refs))
        comps = []
        for cp in sorted(a['comps'].values(), key=lambda x: (x['atualizado_em'] or '', x['id']), reverse=True):
            if base_id and (cp.get('base_id') or 1) != base_id:
                continue
            try:
                k = calc.composicao(cod_comp(cp['id']))
                total, n, faltam, div = k['custo_total'], len(k['itens']), k['itens_sem_preco'], k.get('divisao')
            except HTTPException:
                total, n, faltam, div = None, 0, 0, None
            comps.append({'codigo': cod_comp(cp['id']), 'descricao': cp['descricao'], 'unidade': cp['unidade'], 'grupo': cp['grupo'] or '',
                          'custo_total': total, 'qtd_itens': n, 'itens_sem_preco': faltam, 'atualizado_em': cp['atualizado_em'],
                          'origem_base': cp['origem_base'] or '', 'origem_codigo': cp['origem_codigo'] or '',
                          'base_id': cp.get('base_id') or 1, 'base_nome': nome_da_base(cp.get('base_id')), 'codigo_exib': exib_comp(dict(cp)), 'codigo_origem': cp.get('codigo_origem') or '',
                          'divisao': div, 'tipo_preco': cp.get('tipo_preco') or 'composto'})
        ins = [{'codigo': cod_ins(i['id']), 'descricao': i['descricao'], 'unidade': i['unidade'], 'tipo': i['tipo'], 'preco': i['preco'],
                'data_preco': i['data_preco'] or '', 'fonte': i['fonte'] or '', 'atualizado_em': i['atualizado_em'],
                'base_id': i.get('base_id') or 1, 'base_nome': nome_da_base(i.get('base_id')), 'codigo_exib': exib_ins(dict(i)), 'codigo_origem': i.get('codigo_origem') or '',
                'grupo': i.get('grupo') or ''}
               for i in sorted(a['insumos'].values(), key=lambda x: x['descricao']) if not base_id or (i.get('base_id') or 1) == base_id]
        return {'composicoes': comps, 'insumos': ins, 'nome_base': a['nome'], 'bases': lista_bases()}


# ---------- nome da base própria (a empresa escolhe como chamar) ----------
def nome_base(c=None):
    return acervo()['nome']


class NomeBase(BaseModel):
    nome: str = Field(min_length=1, max_length=40)


def _nome_valido(c, nome, fora=None):
    nome = ' '.join((nome or '').split())
    if not nome:
        raise HTTPException(422, 'Dê um nome à base.')
    if nome.upper() in BASES_OFICIAIS:
        raise HTTPException(422, f'{nome.upper()} é o nome de uma base oficial. Escolha outro para a sua.')
    for r in c.execute('SELECT id, nome FROM base_propria').fetchall():
        if r['id'] != fora and sem_acento(r['nome']) == sem_acento(nome):
            raise HTTPException(409, f'Já existe uma base chamada "{r["nome"]}".')
    return nome


def checar_base_propria(c, base_id):
    if not c.execute('SELECT 1 FROM base_propria WHERE id = ?', (base_id,)).fetchone():
        raise HTTPException(404, 'Base própria não encontrada.')


def lista_bases():
    a = acervo()
    n_comp, n_ins = {}, {}
    for x in a['comps'].values():
        n_comp[x.get('base_id') or 1] = n_comp.get(x.get('base_id') or 1, 0) + 1
    for x in a['insumos'].values():
        n_ins[x.get('base_id') or 1] = n_ins.get(x.get('base_id') or 1, 0) + 1
    enc = a['encargos']
    return [{'id': b['id'], 'nome': b['nome'], 'descricao': b.get('descricao') or '', 'composicoes': n_comp.get(b['id'], 0),
             'insumos': n_ins.get(b['id'], 0), 'encargo_base_id': b.get('encargo_base_id'),
             'encargo_base_nome': (enc.get(b.get('encargo_base_id')) or {}).get('nome')} for b in a['bases'].values()]


@router.get('/proprias/codigos')
def codigos():
    """Código interno de cada item próprio -> [código mostrado (o número dentro da base), nome da base]."""
    return mapa_codigos()


@router.get('/proprias/bases')
def listar_bases():
    return lista_bases()


class NovaBase(BaseModel):
    nome: str = Field(min_length=1, max_length=40)
    descricao: str = Field('', max_length=400)


@router.post('/proprias/bases', status_code=201)
def criar_base(d: NovaBase):
    with gravando() as c:
        cur = c.execute('INSERT INTO base_propria (nome, descricao, criado_em) VALUES (?,?,?)', (_nome_valido(c, d.nome), d.descricao.strip(), orc_mod.agora()))
        novo = cur.lastrowid
    return next(b for b in lista_bases() if b['id'] == novo)


@router.patch('/proprias/bases/{base_id}')
def renomear_base_n(base_id: int, d: NovaBase):
    with gravando() as c:
        checar_base_propria(c, base_id)
        c.execute('UPDATE base_propria SET nome = ?, descricao = ? WHERE id = ?', (_nome_valido(c, d.nome, base_id), d.descricao.strip(), base_id))
    return next(b for b in lista_bases() if b['id'] == base_id)


class EncargosDaBase(BaseModel):
    encargo_base_id: int = Field(ge=0)  # 0 = desligar (cada composição volta aos encargos como vêm nas bases)
    simular: bool = False


@router.post('/proprias/bases/{base_id}/encargos')
def encargos_da_base(base_id: int, d: EncargosDaBase):
    """Liga todas as composições de uma base própria a uma base de encargos da empresa (ou desliga).
    Com simular, devolve o custo de cada composição antes e depois, sem gravar."""
    a = acervo()
    if base_id not in a['bases']:
        raise HTTPException(404, 'Essa base própria não existe.')
    alvo = d.encargo_base_id or None
    if alvo and alvo not in a['encargos']:
        raise HTTPException(404, 'Essa base de encargos não existe.')

    def mudar(cp):
        if (cp.get('base_id') or 1) != base_id:
            return cp
        if alvo:
            return dict(cp, encargos_modo='empresa', encargo_base_id=alvo)
        return dict(cp, encargos_modo='base', encargo_base_id=None) if cp.get('encargo_base_id') == (a['bases'][base_id].get('encargo_base_id')) else cp

    refs = _refs_do_mes(None)
    antes = Calculo(None, dict(refs), a)
    depois = Calculo(None, dict(refs), dict(a, comps={k: mudar(v) for k, v in a['comps'].items()}, calcs={}))
    linhas = []
    for cid, cp in sorted(a['comps'].items()):
        if (cp.get('base_id') or 1) != base_id:
            continue
        cod = cod_comp(cid)
        x, y = antes.composicao(cod)['custo_total'] or 0.0, depois.composicao(cod)['custo_total'] or 0.0
        if abs(x - y) >= 0.005:
            linhas.append({'codigo': cod, 'codigo_exib': exib_comp(cp), 'descricao': cp['descricao'], 'unidade': cp['unidade'],
                           'antes': round(x, 2), 'depois': round(y, 2)})
    linhas.sort(key=lambda l: -abs(l['depois'] - l['antes']))
    total = sum(1 for cp in a['comps'].values() if (cp.get('base_id') or 1) == base_id)
    res = {'composicoes': total, 'mudam': linhas, 'encargo_base_id': alvo,
           'encargo_base_nome': (a['encargos'].get(alvo) or {}).get('nome')}
    if d.simular:
        return res
    with gravando() as c:
        c.execute('UPDATE base_propria SET encargo_base_id = ? WHERE id = ?', (alvo, base_id))
        if not alvo:  # desligar: as que seguiam a base voltam aos encargos das bases oficiais
            ant = a['bases'][base_id].get('encargo_base_id')
            if ant:
                c.execute("UPDATE composicao_propria SET encargos_modo = 'base', encargo_base_id = NULL WHERE base_id = ? AND encargo_base_id = ?",
                          (base_id, ant))
    return res


def _nome_copia(c, nome):
    """"Nome (cópia)", "Nome (cópia 2)"... cabendo em 40 caracteres e sem repetir o de outra base."""
    usados = {sem_acento(r['nome']) for r in c.execute('SELECT nome FROM base_propria').fetchall()}
    n = 1
    while True:
        sufixo = ' (cópia)' if n == 1 else f' (cópia {n})'
        nome_novo = nome[:40 - len(sufixo)].rstrip() + sufixo
        if sem_acento(nome_novo) not in usados:
            return nome_novo
        n += 1


def _copiar_linha(c, tabela, linha, troca):
    """Insere uma cópia da linha (todas as colunas menos o id), com os valores de `troca` no lugar. Devolve o id novo."""
    d = {k: v for k, v in dict(linha).items() if k != 'id'} | troca
    cols = list(d)
    return c.execute(f'INSERT INTO {tabela} ({", ".join(cols)}) VALUES ({",".join("?" * len(cols))})', [d[k] for k in cols]).lastrowid


@router.post('/proprias/bases/{base_id}/duplicar', status_code=201)
def duplicar_base(base_id: int):
    """Copia a base inteira (insumos, composições e itens) para uma base nova, para editar em separado. Os itens que
    apontam para insumos e composições da própria base passam a apontar para as cópias; os de outras bases e das bases
    oficiais ficam como estão."""
    agora = orc_mod.agora()
    with gravando() as c:
        b = c.execute('SELECT * FROM base_propria WHERE id = ?', (base_id,)).fetchone()
        if not b:
            raise HTTPException(404, 'Base própria não encontrada.')
        nova = c.execute('INSERT INTO base_propria (nome, descricao, criado_em) VALUES (?,?,?)',
                         (_nome_copia(c, b['nome']), b['descricao'] or '', agora)).lastrowid
        c.execute('UPDATE base_propria SET encargo_base_id = ? WHERE id = ?', (dict(b).get('encargo_base_id'), nova))
        mapa = {}  # código antigo -> código novo (I0001 -> I0042, P0003 -> P0050)
        for i in c.execute('SELECT * FROM insumo_proprio WHERE base_id = ? ORDER BY id', (base_id,)).fetchall():
            mapa[cod_ins(i['id'])] = cod_ins(_copiar_linha(c, 'insumo_proprio', i, {'base_id': nova, 'criado_em': agora, 'atualizado_em': agora}))
        comps = c.execute('SELECT * FROM composicao_propria WHERE base_id = ? ORDER BY id', (base_id,)).fetchall()
        novas = {}
        for cp in comps:
            novas[cp['id']] = _copiar_linha(c, 'composicao_propria', cp, {'base_id': nova, 'criado_em': agora, 'atualizado_em': agora})
            mapa[cod_comp(cp['id'])] = cod_comp(novas[cp['id']])
        for velho, novo in novas.items():
            for it in c.execute('SELECT * FROM composicao_propria_item WHERE composicao_id = ? ORDER BY ordem, id', (velho,)).fetchall():
                cod = mapa.get(it['codigo'], it['codigo']) if it['base'] == BASE else it['codigo']
                _copiar_linha(c, 'composicao_propria_item', it, {'composicao_id': novo, 'codigo': cod})
    return next(x for x in lista_bases() if x['id'] == nova)


@router.delete('/proprias/bases/{base_id}')
def excluir_base(base_id: int):
    """Exclui a base com todas as suas composições e insumos. Recusa se algum item dela estiver num orçamento ou for usado
    por composição de outra base, para nenhum orçamento perder preço."""
    a = acervo()
    if base_id not in a['bases']:
        raise HTTPException(404, 'Base própria não encontrada.')
    if len(a['bases']) == 1:
        raise HTTPException(409, 'Esta é a única base própria. Crie outra antes de excluir esta.')
    comps = {cod_comp(i) for i, x in a['comps'].items() if (x.get('base_id') or 1) == base_id}
    ins = {cod_ins(i) for i, x in a['insumos'].items() if (x.get('base_id') or 1) == base_id}
    fora = [cod_comp(cid) for cid, itens in a['itens'].items() if (a['comps'].get(cid, {}).get('base_id') or 1) != base_id
            and any(it['base'] == BASE and it['codigo'] in (comps | ins) for it in itens)]
    if fora:
        raise HTTPException(409, f'Itens desta base são usados em composições de outra base ({", ".join(sorted(fora)[:5])}). Troque-os antes de excluir.')
    with gravando() as c:
        em_orc = c.execute("SELECT DISTINCT o.nome FROM item i JOIN orcamento o ON o.id = i.orcamento_id WHERE i.base = 'PROPRIA' AND i.codigo IN (" +
                           ','.join('?' * len(comps | ins)) + ')', sorted(comps | ins)).fetchall() if comps | ins else []
        if em_orc:
            raise HTTPException(409, f'Itens desta base estão em orçamentos ({", ".join(r[0] for r in em_orc[:3])}). Tire-os de lá antes de excluir a base.')
        ids = [id_de(x, 'P') for x in comps]
        for cid in ids:
            c.execute('DELETE FROM composicao_propria_item WHERE composicao_id = ?', (cid,))
        c.execute('DELETE FROM composicao_propria WHERE base_id = ?', (base_id,))
        c.execute('DELETE FROM insumo_proprio WHERE base_id = ?', (base_id,))
        c.execute('DELETE FROM base_propria WHERE id = ?', (base_id,))
    return {'ok': True, 'composicoes': len(comps), 'insumos': len(ins)}


@router.patch('/proprias/base')
def renomear_base(d: NomeBase):
    """Renomeia a primeira base (como era quando só havia uma)."""
    return {'nome_base': renomear_base_n(min(acervo()['bases']), NovaBase(nome=d.nome))['nome']}


@router.post('/proprias/insumos', status_code=201)
def criar_insumo(d: NovoInsumo):
    with gravando() as c:
        checar_base_propria(c, d.base_id)
        cur = c.execute('INSERT INTO insumo_proprio (descricao, unidade, tipo, preco, data_preco, fonte, criado_em, atualizado_em, base_id) VALUES (?,?,?,?,?,?,?,?,?)',
                        (d.descricao.strip(), d.unidade.strip(), d.tipo, d.preco, d.data_preco, d.fonte.strip(), orc_mod.agora(), orc_mod.agora(), d.base_id))
        return ficha_insumo_c(c, cur.lastrowid)


def ficha_insumo_c(c, iid):
    i = c.execute('SELECT * FROM insumo_proprio WHERE id = ?', (iid,)).fetchone()
    return {'codigo': cod_ins(i['id']), 'descricao': i['descricao'], 'unidade': i['unidade'], 'tipo': i['tipo'], 'preco': i['preco'],
            'data_preco': i['data_preco'] or '', 'fonte': i['fonte'] or '', 'base_id': i['base_id'] or 1, 'codigo_origem': i['codigo_origem'] or ''}


@router.patch('/proprias/insumos/{codigo}')
def editar_insumo(codigo: str, d: EdicaoInsumo):
    iid = id_de(codigo, 'I')
    campos = {k: (v.strip() if isinstance(v, str) else v) for k, v in d.model_dump(exclude_unset=True).items()}
    with gravando() as c:
        if not c.execute('SELECT 1 FROM insumo_proprio WHERE id = ?', (iid,)).fetchone():
            raise HTTPException(404, f'O insumo próprio {codigo} não existe.')
        if campos:
            c.execute(f"UPDATE insumo_proprio SET {', '.join(f'{k} = ?' for k in campos)}, atualizado_em = ? WHERE id = ?", list(campos.values()) + [orc_mod.agora(), iid])
        return ficha_insumo_c(c, iid)


def _quem_usa(c, base_tipo, codigo):
    return [cod_comp(r['composicao_id']) for r in c.execute('SELECT DISTINCT composicao_id FROM composicao_propria_item WHERE base = ? AND tipo = ? AND codigo = ?',
                                                             (BASE, base_tipo, codigo)).fetchall()]


@router.delete('/proprias/insumos/{codigo}')
def excluir_insumo(codigo: str):
    iid = id_de(codigo, 'I')
    with gravando() as c:
        usam = _quem_usa(c, 'insumo', cod_ins(iid))
        if usam:
            raise HTTPException(409, f'O insumo {cod_ins(iid)} é usado em {", ".join(usam)}. Tire-o dessas composições antes de excluir.')
        c.execute('DELETE FROM insumo_proprio WHERE id = ?', (iid,))
        return {'ok': True}


@router.post('/proprias/composicoes', status_code=201)
def criar_composicao(d: NovaComposicao, refs: str = ''):
    with gravando() as c:
        checar_base_propria(c, d.base_id)
        cur = c.execute('INSERT INTO composicao_propria (descricao, unidade, grupo, observacoes, criado_em, atualizado_em, base_id) VALUES (?,?,?,?,?,?,?)',
                        (d.descricao.strip(), d.unidade.strip(), d.grupo.strip(), d.observacoes.strip(), orc_mod.agora(), orc_mod.agora(), d.base_id))
        novo = cur.lastrowid
    return ficha_composicao(cod_comp(novo), refs)


@router.get('/proprias/composicoes/{codigo}')
def obter_composicao(codigo: str, refs: str = ''):
    return ficha_composicao(codigo, refs)


@router.patch('/proprias/composicoes/{codigo}')
def editar_composicao(codigo: str, d: EdicaoComposicao, refs: str = ''):
    cid = id_de(codigo, 'P')
    campos = {k: (v.strip() if isinstance(v, str) else v) for k, v in d.model_dump(exclude_unset=True).items() if v is not None}
    if 'encargos_extra' in campos:
        campos['encargos_extra'] = json.dumps([x for x in campos['encargos_extra'] if x['descricao'].strip() or x['valor']], ensure_ascii=False)
    if campos.get('encargo_base_id') == 0:
        campos['encargo_base_id'] = None
    with gravando() as c:
        if campos.get('encargo_base_id') and not c.execute('SELECT 1 FROM encargo_base WHERE id = ?', (campos['encargo_base_id'],)).fetchone():
            raise HTTPException(404, 'Base de encargos não encontrada.')
        if not c.execute('SELECT 1 FROM composicao_propria WHERE id = ?', (cid,)).fetchone():
            raise HTTPException(404, f'A composição própria {codigo} não existe.')
        if campos:
            c.execute(f"UPDATE composicao_propria SET {', '.join(f'{k} = ?' for k in campos)}, atualizado_em = ? WHERE id = ?", list(campos.values()) + [orc_mod.agora(), cid])
    return ficha_composicao(codigo, refs)


@router.delete('/proprias/composicoes/{codigo}')
def excluir_composicao(codigo: str):
    cid = id_de(codigo, 'P')
    with gravando() as c:
        usam = [x for x in _quem_usa(c, 'servico', cod_comp(cid)) if x != cod_comp(cid)]
        if usam:
            raise HTTPException(409, f'{cod_comp(cid)} é usada em {", ".join(usam)}. Tire-a dessas composições antes de excluir.')
        c.execute('DELETE FROM composicao_propria_item WHERE composicao_id = ?', (cid,))
        c.execute('DELETE FROM composicao_propria WHERE id = ?', (cid,))
        return {'ok': True}


def _tocar(c, cid):
    c.execute('UPDATE composicao_propria SET atualizado_em = ? WHERE id = ?', (orc_mod.agora(), cid))


@router.post('/proprias/composicoes/{codigo}/itens', status_code=201)
def novo_item(codigo: str, d: NovoItem, refs: str = ''):
    cid = id_de(codigo, 'P')
    with gravando() as c:
        if not c.execute('SELECT 1 FROM composicao_propria WHERE id = ?', (cid,)).fetchone():
            raise HTTPException(404, f'A composição própria {codigo} não existe.')
        calc = Calculo(c, ler_refs(refs))
        if d.base == BASE:
            alvo = calc.insumo_proprio(d.codigo) if d.tipo == 'insumo' else None
            if d.tipo == 'servico':
                if id_de(d.codigo, 'P') == cid:
                    raise HTTPException(422, 'Uma composição não pode usar a si mesma.')
                alvo = calc.composicao(d.codigo)
                # a composição que entra não pode usar esta (ciclo)
                if cod_comp(cid) in _todas_dependencias(c, id_de(d.codigo, 'P')):
                    raise HTTPException(422, f'{alvo["codigo"]} já usa {cod_comp(cid)}: incluir criaria um ciclo.')
            if not alvo:
                raise HTTPException(404, f'O item próprio {d.codigo} não existe.')
            desc, un, cod = alvo['descricao'], alvo['unidade'], alvo['codigo']
        else:
            o = calc.oficial(d.tipo, d.base, d.codigo)
            if not o:
                raise HTTPException(404, f'{d.codigo}/{d.base} não existe na data-base escolhida para a {d.base}.')
            desc, un, cod = o['descricao'], o['unidade'], o['codigo']
        ordem = c.execute('SELECT COALESCE(MAX(ordem), 0) + 1 FROM composicao_propria_item WHERE composicao_id = ?', (cid,)).fetchone()[0]
        cur = c.execute('INSERT INTO composicao_propria_item (composicao_id, ordem, tipo, base, codigo, qtd, descricao, unidade) VALUES (?,?,?,?,?,?,?,?)',
                        (cid, ordem, d.tipo, d.base, cod, d.qtd, desc, un))
        novo = cur.lastrowid
        _tocar(c, cid)
    r = ficha_composicao(codigo, refs); r['item_criado'] = novo
    return r


def _todas_dependencias(c, cid, vistos=None):
    vistos = vistos if vistos is not None else set()
    for r in c.execute("SELECT codigo FROM composicao_propria_item WHERE composicao_id = ? AND base = ? AND tipo = 'servico'", (cid, BASE)).fetchall():
        if r['codigo'] not in vistos:
            vistos.add(r['codigo'])
            _todas_dependencias(c, id_de(r['codigo'], 'P'), vistos)
    return vistos


def _item(c, iid):
    it = c.execute('SELECT * FROM composicao_propria_item WHERE id = ?', (iid,)).fetchone()
    if not it:
        raise HTTPException(404, 'Item não encontrado.')
    return it


@router.patch('/proprias/itens/{iid}')
def editar_item(iid: int, d: EdicaoItem, refs: str = ''):
    with gravando() as c:
        it = _item(c, iid)
        c.execute('UPDATE composicao_propria_item SET qtd = ? WHERE id = ?', (d.qtd, iid)); _tocar(c, it['composicao_id'])
    return ficha_composicao(cod_comp(it['composicao_id']), refs)


@router.delete('/proprias/itens/{iid}')
def excluir_item(iid: int, refs: str = ''):
    with gravando() as c:
        it = _item(c, iid)
        c.execute('DELETE FROM composicao_propria_item WHERE id = ?', (iid,)); _tocar(c, it['composicao_id'])
    r = ficha_composicao(cod_comp(it['composicao_id']), refs)
    r['desfazer'] = {'tipo': it['tipo'], 'base': it['base'], 'codigo': it['codigo'], 'qtd': it['qtd']}
    return r


@router.post('/proprias/itens/{iid}/mover')
def mover_item(iid: int, direcao: Literal['cima', 'baixo'], refs: str = ''):
    with gravando() as c:
        it = _item(c, iid)
        ids = [r['id'] for r in c.execute('SELECT id FROM composicao_propria_item WHERE composicao_id = ? ORDER BY ordem, id', (it['composicao_id'],)).fetchall()]
        k = ids.index(iid); j = k - 1 if direcao == 'cima' else k + 1
        if 0 <= j < len(ids):
            ids[k], ids[j] = ids[j], ids[k]
            for n, x in enumerate(ids, 1):
                c.execute('UPDATE composicao_propria_item SET ordem = ? WHERE id = ?', (n, x))
            _tocar(c, it['composicao_id'])
    return ficha_composicao(cod_comp(it['composicao_id']), refs)


@router.post('/proprias/copiar/{base}/{codigo}', status_code=201)
def copiar_oficial(base: str, codigo: str, ref: Optional[str] = None, refs: str = '', base_id: int = 1):
    """Nova composição própria com os itens de uma composição oficial (para ajustar coeficientes, trocar ou tirar itens)."""
    base = base.upper()
    if base not in BASES_OFICIAIS:
        raise HTTPException(404, 'Base não encontrada.')
    with orc_mod._base_conn() as b:
        mes = orc_mod.mes_para_base(b, base, ref or orc_mod.ultimo_por_base(b).get(base))
        s = b.execute('''SELECT s.codigo, s.descricao, s.unidade, s.grupo FROM servico s WHERE s.base = ? AND s.referencia = ?
            AND (s.codigo = ? OR ltrim(s.codigo, '0') = ltrim(?, '0'))''', (base, mes, codigo, codigo)).fetchone()
        comp = b.execute('SELECT modelo, prod_equipe FROM composicao WHERE base = ? AND codigo = ? AND referencia = ?', (base, s['codigo'] if s else codigo, mes)).fetchone()
        if not s or not comp:
            raise HTTPException(404, f'A composição {codigo}/{base} não existe nesse mês.')
        itens = b.execute('''SELECT secao, base, codigo, eh_servico, descricao, unidade, qtd FROM composicao_item
            WHERE composicao_base = ? AND composicao = ? AND referencia = ? AND codigo != '' AND qtd IS NOT NULL ORDER BY ordem''', (base, s['codigo'], mes)).fetchall()
    # no modelo DNIT (equipe com produção), equipamento e mão de obra viram coeficiente por unidade (qtd ÷ produção)
    prod = comp['prod_equipe'] if comp['modelo'] == 'DNIT' and comp['prod_equipe'] else None
    with gravando() as c:
        checar_base_propria(c, base_id)
        cur = c.execute('''INSERT INTO composicao_propria (descricao, unidade, grupo, observacoes, origem_base, origem_codigo, criado_em, atualizado_em, base_id)
            VALUES (?,?,?,?,?,?,?,?,?)''', (f"{s['descricao']} (ajustada)", s['unidade'], s['grupo'] or '',
                                         f'Criada a partir de {s["codigo"]}/{base} de {mes}.' + (' Sem o FIC (fator de influência de chuvas), que o DNIT calcula sobre a execução e não é um item.' if base == 'SICRO' else ''),
                                         base, s['codigo'], orc_mod.agora(), orc_mod.agora(), base_id))
        novo = cur.lastrowid
        n = 0
        for it in itens:
            if it['secao'] in ('FIC', 'TRANSPORTE'):
                continue  # FIC e transporte do DNIT não são itens com preço próprio
            qtd = it['qtd'] / prod if prod and it['secao'] in ('EQUIPAMENTO', 'MAO_DE_OBRA') else it['qtd']
            n += 1
            c.execute('INSERT INTO composicao_propria_item (composicao_id, ordem, tipo, base, codigo, qtd, descricao, unidade) VALUES (?,?,?,?,?,?,?,?)',
                      (novo, n, 'servico' if it['eh_servico'] else 'insumo', it['base'], it['codigo'], qtd, it['descricao'], it['unidade']))
    return ficha_composicao(cod_comp(novo), refs)


@router.post('/proprias/composicoes/{codigo}/duplicar', status_code=201)
def duplicar(codigo: str, refs: str = ''):
    cid = id_de(codigo, 'P')
    with gravando() as c:
        cp = c.execute('SELECT * FROM composicao_propria WHERE id = ?', (cid,)).fetchone()
        if not cp:
            raise HTTPException(404, f'A composição própria {codigo} não existe.')
        cp = dict(cp)
        cur = c.execute('''INSERT INTO composicao_propria (descricao, unidade, grupo, observacoes, origem_base, origem_codigo, criado_em, atualizado_em, base_id)
            VALUES (?,?,?,?,?,?,?,?,?)''', (f"{cp['descricao']} (cópia)", cp['unidade'], cp['grupo'], cp['observacoes'], cp['origem_base'], cp['origem_codigo'],
                                         orc_mod.agora(), orc_mod.agora(), cp['base_id'] or 1))
        novo = cur.lastrowid
        # a cópia leva também o preço informado (proposta), se houver
        c.execute('''UPDATE composicao_propria SET tipo_preco = ?, preco_inf_mo = ?, preco_inf_mat = ?, preco_inf_equip = ?, preco_inf_terc = ?,
            proposta = ?, data_proposta = ? WHERE id = ?''', (cp.get('tipo_preco') or 'composto', cp.get('preco_inf_mo'), cp.get('preco_inf_mat'),
                                                             cp.get('preco_inf_equip'), cp.get('preco_inf_terc'), cp.get('proposta') or '', cp.get('data_proposta') or '', novo))
        c.execute('''UPDATE composicao_propria SET encargos_modo = ?, encargo_social_emp = ?, encargos_extra = ?, encargo_base_id = ?, encargo_base_tipo = ?
            WHERE id = ?''', (cp.get('encargos_modo') or 'base', cp.get('encargo_social_emp'), cp.get('encargos_extra') or '',
                              cp.get('encargo_base_id'), cp.get('encargo_base_tipo') or 'horista', novo))
        for it in c.execute('SELECT * FROM composicao_propria_item WHERE composicao_id = ? ORDER BY ordem, id', (cid,)).fetchall():
            c.execute('INSERT INTO composicao_propria_item (composicao_id, ordem, tipo, base, codigo, qtd, descricao, unidade) VALUES (?,?,?,?,?,?,?,?)',
                      (novo, it['ordem'], it['tipo'], it['base'], it['codigo'], it['qtd'], it['descricao'], it['unidade']))
    return ficha_composicao(cod_comp(novo), refs)
