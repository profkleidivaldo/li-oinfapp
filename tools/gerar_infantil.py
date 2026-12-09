#!/usr/bin/env python3
"""Busca as lições infantis (Iniciantes, Jardim e Primários) do Alive in Jesus na API da Adventech, baixa as imagens
(já reduzidas), traduz do inglês para o português, cria quiz e missão de cada dia com o Groq e grava
data/infantil/*.json. Também mantém o repositório pequeno (apaga o que não é mais usado).

Roda no GitHub Actions — veja .github/workflows/infantil.yml.

Uso:
  python tools/gerar_infantil.py                 # trimestre atual (e o próximo, se já existir)
  python tools/gerar_infantil.py 2026-04         # um trimestre específico
  python tools/gerar_infantil.py 2026-04 pr      # só um nível

Variáveis de ambiente (opcionais):
  GROQ_API_KEY   liga a tradução e os quizzes com IA gratuita (Groq). Sem ela: tradução pelo Argos/Google, sem quizzes.
  API_BASE       raiz da API (padrão: https://sabbath-school.adventech.io/api/v3/en/aij)
  TRADUTOR       "ia" | "argos" | "google" | "teste" (teste não traduz de verdade; só para testar)
  SEMANAS_IA     quantas semanas por nível a IA processa em cada execução (padrão 1, para não estourar a cota grátis)
"""
import datetime, glob, hashlib, io, json, os, random, re, shutil, sys, time, urllib.parse, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ia

API = os.environ.get('API_BASE', 'https://sabbath-school.adventech.io/api/v3/en/aij').rstrip('/')
OUT = 'data/infantil'
IMG = 'img/infantil'
CACHE_FILE = f'{OUT}/_traducao.json'
UA = {'User-Agent': 'Mozilla/5.0 (licao-infantil; uso na igreja)'}
IMG_MAX = 1100      # lado maior da imagem, em pixels
IMG_QUALIDADE = 74  # qualidade do JPEG

# código usado pela Adventech no final do id → (nome, idade, emoji, perguntas por dia, alternativas por pergunta)
NIVEIS = {
    'bg': ('Iniciantes', '1 a 3 anos', '🐣', 0, 0),   # história em slides + atividades + texto para os pais (sem quiz)
    'kd': ('Jardim', '4 a 6 anos', '🌱', 2, 3),
    'pr': ('Primários', '7 a 9 anos', '⭐', 3, 4),
}
LEGADOS = ('jr', 'tn')   # níveis que existiram antes: são apagados do repositório
OBSOLETOS = ['tools/gerar_pdf.py', 'tools/fontes_pdf.json', 'tools/niveis_ativos.json', f'{OUT}/_organizado.json']
MANTER_TRIMESTRES = 2          # quantos trimestres guardar por nível
SEMANAS_IA = max(0, int(os.environ.get('SEMANAS_IA', '1') or 1))   # semanas por nível, por execução, que podem gastar a IA

# ---------------------------------------------------------------- rede
def http(url, data=None, headers=None, tries=3, raw=False):
    h = dict(UA); h.update(headers or {})
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=h)
            with urllib.request.urlopen(req, timeout=45) as r:
                b = r.read()
                return b if raw else json.loads(b.decode('utf8'))
        except urllib.error.HTTPError as e:
            if e.code in (404, 403, 410):
                return None
            err = e
            wait = int(os.environ.get('ESPERA_429', '20')) * (i + 1) if e.code == 429 else 2 * (i + 1)
        except ValueError:  # resposta não é JSON (ex.: página HTML de "não existe")
            return None
        except Exception as e:
            err = e
            wait = 2 * (i + 1)
        if i < tries - 1:
            time.sleep(wait)
    print('  falhou:', url, err, file=sys.stderr)
    return None

# ---------------------------------------------------------------- limpeza do markdown da Adventech
def limpa(md):
    """Texto simples a partir do markdown da API (remove estilos ^[..]({..}), links e ênfases)."""
    if isinstance(md, dict):
        md = md.get('markdown') or md.get('text') or md.get('title') or ''
    if not isinstance(md, str):
        return ''
    s = md
    for _ in range(3):  # estilos aninhados
        s = re.sub(r'\^\[([^\]]*)\]\(\{[^)]*\}\)', r'\1', s)
    s = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', s)
    s = re.sub(r'\[([^\]]*)\]\((?:sspm\w+|https?|mailto)[^)]*\)', r'\1', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = re.sub(r'(\*\*|__)(.+?)\1', r'\2', s)
    s = re.sub(r'(?<![\w*])[*_](\S(?:.*?\S)?)[*_](?![\w*])', r'\1', s)
    s = re.sub(r'^\s{0,3}#{1,6}\s*', '', s)
    return re.sub(r'[ \t]+', ' ', s).strip()

def blocos(lista, nivel=0, bg=False):
    """Converte os blocos da API em blocos simples: p, h, li, img (excertos bíblicos são ignorados)."""
    out = []
    if not isinstance(lista, list):
        return out
    for b in lista:
        if not isinstance(b, dict):
            continue
        t = b.get('type')
        if t == 'paragraph':
            x = limpa(b.get('markdown'))
            if x:
                est = ((b.get('style') or {}).get('text') or {})
                # Iniciantes: títulos de atividade ("Create", "Explore"...) vêm como parágrafo grande e curto
                out.append({'k': 'h' if (bg and est.get('size') == 'lg' and len(x) <= 30) else 'p', 'e': x})
        elif t == 'heading':
            x = limpa(b.get('markdown'))
            if x: out.append({'k': 'h', 'e': x})
        elif t == 'list':
            for it in b.get('items') or []:
                if not isinstance(it, dict):
                    continue
                x = limpa(it.get('markdown'))
                if x: out.append({'k': 'li', 'e': x})
                out += blocos(it.get('nested'), nivel + 1, bg)
        elif t == 'image':
            if isinstance(b.get('src'), str) and b['src']:
                out.append({'k': 'img', 'src': b['src'], 'e': limpa(b.get('caption'))})
        elif t == 'blockquote' and bg and b.get('items'):
            out += blocos(b['items'], nivel + 1, bg)      # citações (Ellen White, Salmos) da seção "para os pais"
        elif t in ('question', 'quote', 'blockquote', 'callout'):
            x = limpa(b.get('markdown') or b.get('text'))
            if x: out.append({'k': 'p', 'e': x})
        # excerpt (texto bíblico em várias versões) e demais tipos: ignorados
    return out

# ---------------------------------------------------------------- tradução
TRAD = os.environ.get('TRADUTOR') or ('ia' if ia.ATIVA else 'google')
cache = {}
if os.path.exists(CACHE_FILE):
    cache = json.load(open(CACHE_FILE, encoding='utf8'))
chave = lambda s: hashlib.sha1(s.encode('utf8')).hexdigest()[:16]
USADOS = set()   # chaves do cache usadas nesta execução (o resto é apagado no fim)

SEP = '\n###\n'
falhas_google = 0  # pedidos seguidos que falharam; com 3 desiste nesta execução (continua na próxima)

def _g(q):
    data = urllib.parse.urlencode({'client': 'gtx', 'sl': 'en', 'tl': 'pt', 'dt': 't', 'q': q}).encode()
    j = http(os.environ.get('GOOGLE_URL', 'https://translate.googleapis.com/translate_a/single'), data=data,
             headers={'Content-Type': 'application/x-www-form-urlencoded'}, tries=3)
    time.sleep(float(os.environ.get('PAUSA_GOOGLE', '2')))
    if not j: return None
    return ''.join(seg[0] for seg in j[0] if seg and seg[0])

def t_google(textos):
    """Agrupa vários textos por pedido (muito menos chance de bloqueio 429)."""
    global falhas_google
    res = [None] * len(textos)
    i = 0
    while i < len(textos) and falhas_google < 3:
        lote, tam = [i], len(textos[i]); i += 1
        while i < len(textos) and len(lote) < 8 and tam + len(textos[i]) < 1500:
            lote.append(i); tam += len(textos[i]); i += 1
        out = _g(SEP.join(textos[k] for k in lote))
        if out is None:
            falhas_google += 1; continue
        falhas_google = 0
        partes = [p.strip() for p in out.split('###')]
        if len(partes) == len(lote):
            for k, p in zip(lote, partes): res[k] = p
        elif len(lote) == 1:
            res[lote[0]] = out.strip()
        else:  # o tradutor mexeu nos separadores: traduz um por um
            for k in lote:
                if falhas_google >= 3: break
                o = _g(textos[k])
                if o is None: falhas_google += 1
                else: falhas_google = 0; res[k] = o.strip()
    if falhas_google >= 3:
        print('  Google Tradutor está bloqueando pedidos; o que faltar será feito na próxima execução.', file=sys.stderr)
    return res

_argos = None
def t_argos(textos):
    """Tradutor gratuito e de código aberto (Argos Translate): roda no próprio servidor, sem limite de pedidos."""
    global _argos
    if _argos is None:
        try:
            import argostranslate.package as pk, argostranslate.translate as tr
            pk.update_package_index()
            alvo = next(p for p in pk.get_available_packages() if p.from_code == 'en' and p.to_code == 'pt')
            pk.install_from_path(alvo.download())
            _argos = tr
            print('  Argos Translate pronto (en→pt)')
        except Exception as e:
            print('  Argos Translate indisponível:', repr(e)[:200], file=sys.stderr)
            _argos = False
    if not _argos:
        return [None] * len(textos)
    res = []
    for s in textos:
        try:
            res.append(_argos.translate(s, 'en', 'pt'))
        except Exception as e:
            print('  Argos falhou num texto:', repr(e)[:120], file=sys.stderr)
            res.append(None)
    return res

PROMPT_IA = ('Você traduz lições da Escola Sabatina infantil (igreja adventista) do inglês para o português do Brasil. '
             'Use linguagem simples e carinhosa para crianças, mantenha os nomes bíblicos na forma usada na Bíblia em português '
             '(ex.: Genesis→Gênesis, Noah→Noé), preserve números, perguntas e emojis. Você recebe um array JSON de textos e responde '
             'SOMENTE com um objeto JSON {"traducoes": [...]} com as traduções na mesma ordem e quantidade.')

def t_ia(textos):
    """Tradução com o Groq, em lotes pequenos por causa dos limites do plano grátis."""
    res = [None] * len(textos)
    def envia(idx):
        j = ia.gera(json.dumps([textos[i] for i in idx], ensure_ascii=False), PROMPT_IA)
        lista = j.get('traducoes') if isinstance(j, dict) else j
        if isinstance(lista, list) and len(lista) == len(idx):
            for i, v in zip(idx, lista): res[i] = str(v).strip()
    lote, tam = [], 0
    for i, s in enumerate(textos):
        lote.append(i); tam += len(s)
        if tam > 3500 or len(lote) >= 25:
            envia(lote); lote, tam = [], 0
    if lote: envia(lote)
    return res

def traduz(textos):
    """Traduz uma lista de textos usando cache; devolve lista na mesma ordem."""
    falta = []
    for s in textos:
        USADOS.add(chave(s))
        if chave(s) not in cache and s not in falta: falta.append(s)
    if falta:
        if TRAD == 'teste':
            novos = ['[PT] ' + s for s in falta]
        elif TRAD == 'ia':
            novos = t_ia(falta)
            faltam = [i for i, v in enumerate(novos) if v is None]
            if faltam:   # o que a IA não traduziu (cota/erro): tenta o Argos e, por último, o Google
                sub = t_argos([falta[i] for i in faltam])
                if all(v is None for v in sub): sub = t_google([falta[i] for i in faltam])
                for i, v in zip(faltam, sub): novos[i] = v
        elif TRAD == 'argos':
            novos = t_argos(falta)
            if all(v is None for v in novos):  # Argos indisponível: tenta o Google
                novos = t_google(falta)
        else:
            novos = t_google(falta)
        for s, v in zip(falta, novos):
            if v: cache[chave(s)] = v
    global FALTOU
    if any(chave(s) not in cache for s in textos): FALTOU = True
    return [cache.get(chave(s), s) for s in textos]  # sem tradução → mantém o inglês (a semana é pulada, veja traduz_semana)

FALTOU = False
class Incompleta(Exception): pass

def salva_cache(podar=False):
    if podar:
        for k in [k for k in cache if k not in USADOS]:
            del cache[k]
    json.dump(cache, open(CACHE_FILE, 'w', encoding='utf8'), ensure_ascii=False, separators=(',', ':'))

# ---------------------------------------------------------------- semanas
def baixa_img(url, pasta, nome):
    """Baixa a figura e guarda como JPEG reduzido (leve para o repositório e para o celular)."""
    rel = f'{pasta}/{nome}.jpg'
    if os.path.exists(rel): return rel
    b = http(url, raw=True)
    if not b: return url  # não baixou: usa o link remoto
    os.makedirs(pasta, exist_ok=True)
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(b))
        if im.mode in ('RGBA', 'LA', 'P'):
            im = im.convert('RGBA')
            fundo = Image.new('RGB', im.size, (255, 253, 248))
            fundo.paste(im, mask=im.split()[-1]); im = fundo
        else:
            im = im.convert('RGB')
        im.thumbnail((IMG_MAX, IMG_MAX))
        im.save(rel, 'JPEG', quality=IMG_QUALIDADE, optimize=True, progressive=True)
        return rel
    except Exception as e:  # sem Pillow ou imagem estranha: guarda como veio
        ext = os.path.splitext(urllib.parse.urlparse(url).path)[1] or '.png'
        rel = f'{pasta}/{nome}{ext}'
        open(rel, 'wb').write(b)
        return rel

def semana_bg(rid, n, j):
    """Iniciantes: cada segmento vira uma "seção" (abas). A história vem em slides (imagem + texto).
    seção = {t, tipo: story|play|pais, sub?, slides?: [{img, al, c?, b:[{k:'p', e}]}], b:[...]}"""
    pasta = f'{IMG}/{rid}'
    secoes = []
    for seg in j['segments']:
        if not isinstance(seg, dict): continue
        nome = seg.get('name') or ''
        tipo = 'story' if seg.get('type') == 'story' else ('play' if 'play' in nome else 'pais')
        sec = {'t': limpa(seg.get('title')), 'tipo': tipo, 'd': '', 'b': []}
        if seg.get('subtitle'): sec['sub'] = limpa(seg['subtitle'])
        if tipo == 'story':
            slides, k = [], 0
            for blk in seg.get('blocks') or []:
                for it in (blk.get('items') or []) if isinstance(blk, dict) else []:
                    if not isinstance(it, dict) or it.get('type') != 'story-slide': continue
                    img = ''
                    if it.get('image'):
                        img = baixa_img(it['image'], pasta, f'{n:02d}-{k:02d}')
                    k += 1
                    paras = [limpa(x) for x in re.split(r'\\\n|\n', it.get('markdown') or '')]
                    paras = [x for x in paras if x]
                    if not slides and len(paras) > 1 and sum(map(len, paras)) < 80:
                        paras = [' '.join(paras)]                 # capa: título numa frase só
                    sl = {'img': img, 'al': it.get('alignment') or 'bottom', 'b': [{'k': 'p', 'e': x} for x in paras]}
                    cor = (((it.get('style') or {}).get('block')) or {}).get('backgroundColor') or ''
                    if re.fullmatch(r'#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?', cor): sl['c'] = cor[:7]
                    if sl['img'] or sl['b']: slides.append(sl)
            if not slides: continue
            sec['slides'] = slides
        else:
            sec['b'] = blocos(seg.get('blocks'), bg=True)
            if not sec['b']: continue
        secoes.append(sec)
    if not secoes: return None
    return {'n': n, 'title': limpa(j.get('title')), 'start': j.get('startDate') or '', 'end': j.get('endDate') or '', 'days': secoes}

def semana(rid, n, j=None):
    j = j or http(f'{API}/{rid}/{n:02d}/index.json')
    if not j or not j.get('segments'): return None
    if rid.endswith('-bg'): return semana_bg(rid, n, j)
    pasta = f'{IMG}/{rid}'
    dias, contador = [], 0
    for seg in j['segments']:
        if not isinstance(seg, dict):
            continue
        bl = blocos(seg.get('blocks'))
        if not bl: continue
        for b in bl:
            if b['k'] == 'img':
                contador += 1
                b['src'] = baixa_img(b['src'], pasta, f'{n:02d}-{contador:02d}')
        dias.append({'t': limpa(seg.get('title')), 'd': seg.get('date') or '', 'b': bl})
    if not dias: return None
    return {'n': n, 'title': limpa(j.get('title')), 'start': j.get('startDate') or '', 'end': j.get('endDate') or '', 'days': dias}

def traduz_semana(w):
    refs = []   # (objeto, campo)
    def add(d, campo):
        if d.get(campo): refs.append((d, campo))
    add(w, 'title')
    for d in w['days']:
        add(d, 't'); add(d, 'sub')
        for b in d['b']: add(b, 'e')
        for sl in d.get('slides', []):
            for b in sl['b']: add(b, 'e')
    # guarda o original em inglês e preenche o português
    orig = [d[c] for d, c in refs]
    global FALTOU
    FALTOU = False
    pt = traduz(orig)
    if FALTOU:
        raise Incompleta()  # não salva semana com pedaços em inglês; o que já foi traduzido fica no cache
    for (d, c), en, x in zip(refs, orig, pt):
        if c == 'e': d['x'] = x                      # bloco: e=inglês, x=português
        else: d[c + '_en'], d[c] = en, x             # título/dia/subtítulo: *_en=inglês, campo=português
    return w

# ---------------------------------------------------------------- quiz e missão (Groq)
def texto_dia(d):
    return '\n'.join((b.get('x') or b['e']) for b in d['b'] if b['k'] in ('p', 'h', 'li') and (b.get('x') or b.get('e')))

def quiz_semana(w, lv, antiga=None):
    """Cria quiz e missão de cada dia e o desafio da semana (perguntas escolhidas dos dias)."""
    nome, idade, _, n_perg, n_opc = NIVEIS[lv]
    por_dia = []
    for i, d in enumerate(w['days']):
        r = ia.quiz_dia(texto_dia(d), idade, n_perg, n_opc)
        if not r and antiga and i < len(antiga['days']):   # IA indisponível agora: aproveita o que já existia
            od = antiga['days'][i]
            if od.get('quiz') and len(od.get('b', [])) == len(d['b']):
                r = {'q': od['quiz'], 'm': od.get('missao', '')}
        if r:
            d['quiz'] = r['q']
            if r.get('m'): d['missao'] = r['m']
            por_dia.append(list(r['q']))
    # desafio da semana: até 6 perguntas, uma de cada dia por rodada
    escolha, rodada = [], 0
    while len(escolha) < 6 and any(len(q) > rodada for q in por_dia):
        for q in por_dia:
            if len(q) > rodada and len(escolha) < 6: escolha.append(q[rodada])
        rodada += 1
    if len(escolha) >= 4:
        random.Random(w['n']).shuffle(escolha)
        w['desafio'] = escolha
    elif antiga and antiga.get('desafio'):
        w['desafio'] = antiga['desafio']
    if ia.disponivel():
        w['qz'] = 1     # quiz concluído: esta semana não gasta mais IA nas próximas execuções


# ---------------------------------------------------------------- ordem e orçamento da IA
def _data(txt):
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', txt or '')
    if m: return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    m = re.search(r'(\d{4})-(\d{2})-(\d{2})', txt or '')
    return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None

def prioridade(j, n, hoje=None):
    """Menor = primeiro: a semana de hoje, depois as próximas, depois as passadas."""
    hoje = hoje or datetime.date.today()
    a, b = _data(j.get('startDate')), _data(j.get('endDate'))
    if a and b:
        if a <= hoje <= b: return (0, 0)
        if a > hoje: return (1, (a - hoje).days)
        return (2, (hoje - b).days)
    return (3, n)

def precisa_ia(antiga):
    """Semana nova (falta traduzir e criar quiz) ou antiga sem quiz concluído."""
    return antiga is None or (ia.ATIVA and not antiga.get('qz'))

def trimestres(arg):
    if arg: return [arg]
    h = datetime.date.today()
    q = (h.month - 1) // 3 + 1
    atual = f'{h.year}-0{q}'
    prox = f'{h.year + (q == 4)}-0{q % 4 + 1}'
    return [atual, prox]

# ---------------------------------------------------------------- limpeza do repositório
def remove_nivel_legado(itens):
    for lv in LEGADOS:
        for k in [k for k, v in itens.items() if v.get('lv') == lv]:
            del itens[k]
        for f in glob.glob(f'{OUT}/*-{lv}.json'):
            os.remove(f); print('removido:', f)
        for d in glob.glob(f'{IMG}/*-{lv}'):
            shutil.rmtree(d, ignore_errors=True); print('removido:', d)

def remove_trimestres_antigos(itens):
    por_nivel = {}
    for k, v in itens.items():
        por_nivel.setdefault(v['lv'], []).append(v['q'])
    for lv, qs in por_nivel.items():
        manter = sorted(set(qs), reverse=True)[:MANTER_TRIMESTRES]
        for k in [k for k, v in itens.items() if v['lv'] == lv and v['q'] not in manter]:
            del itens[k]
            if os.path.exists(f'{OUT}/{k}.json'):
                os.remove(f'{OUT}/{k}.json'); print('removido (trimestre antigo):', k)

def remove_imagens_orfas():
    usadas = set()
    for f in glob.glob(f'{OUT}/*.json'):
        if os.path.basename(f) in ('index.json',) or os.path.basename(f).startswith('_'): continue
        try:
            d = json.load(open(f, encoding='utf8'))
        except Exception:
            return   # não conseguiu ler algum arquivo: por segurança não apaga nada
        for w in d.get('weeks', []):
            for dia in w.get('days', []):
                for b in dia.get('b', []):
                    if b.get('k') == 'img': usadas.add(os.path.normpath(b['src']))
                for sl in dia.get('slides', []):
                    if sl.get('img'): usadas.add(os.path.normpath(sl['img']))
    if not usadas: return
    apagadas = 0
    for raiz, _, arqs in os.walk(IMG):
        for a in arqs:
            p = os.path.normpath(os.path.join(raiz, a))
            if p not in usadas and not a.startswith('.'):
                os.remove(p); apagadas += 1
    for raiz, dirs, arqs in os.walk(IMG, topdown=False):
        if raiz != IMG and not os.listdir(raiz): os.rmdir(raiz)
    if apagadas: print(f'imagens sem uso removidas: {apagadas}')

def tamanho(pasta):
    return sum(os.path.getsize(os.path.join(r, a)) for r, _, fs in os.walk(pasta) for a in fs) / 1e6 if os.path.isdir(pasta) else 0

def main():
    arg = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != 'auto' else None
    niveis = [n for n in (sys.argv[2].split(',') if len(sys.argv) > 2 else list(NIVEIS)) if n in NIVEIS]
    os.makedirs(OUT, exist_ok=True)
    idx_path = f'{OUT}/index.json'
    idx = json.load(open(idx_path, encoding='utf8')) if os.path.exists(idx_path) else {'items': []}
    itens = {i['id']: i for i in idx['items']}
    print(f'IA: no máximo {SEMANAS_IA} semana(s) por nível em cada execução, começando pela semana de hoje')
    print(f'tradutor: {TRAD} | quizzes: {"sim (Groq)" if ia.ATIVA else "não (sem GROQ_API_KEY)"} | API: {API}')
    problemas = 0
    puladas = 0
    ORCAMENTO = {lv: SEMANAS_IA for lv in NIVEIS}
    for q in trimestres(arg):
        for lv in niveis:
            rid = f'{q}-{lv}'
            # o trimestre "existe" se QUALQUER semana existir (Iniciantes às vezes começa a partir da semana 5)
            existe = any(http(f'{API}/{rid}/{k:02d}/index.json', tries=1) for k in range(1, 14))
            if not existe and not os.path.exists(f'{OUT}/{rid}.json'):
                print(f'{rid}: não encontrado (ignorado)'); continue
            antigo = {}
            if os.path.exists(f'{OUT}/{rid}.json'):   # semanas já prontas ficam se esta execução não conseguir refazê-las
                try: antigo = {w['n']: w for w in json.load(open(f'{OUT}/{rid}.json', encoding='utf8')).get('weeks', [])}
                except Exception: antigo = {}
            novas = {}
            # 1) só consulta o cabeçalho das semanas (barato) para saber a ordem; 2) processa a de hoje primeiro
            js = {}
            for n in range(1, 15):
                j = http(f'{API}/{rid}/{n:02d}/index.json')
                if not j or not j.get('segments'):
                    continue   # semana ainda não publicada: tenta as outras (não para na 1)
                js[n] = j
            usa_ia = ia.ATIVA and TRAD == 'ia'
            for n in sorted(js, key=lambda k: prioridade(js[k], k)):
                if antigo.get(n) and not precisa_ia(antigo.get(n)):
                    continue                                   # semana pronta: não gasta nada
                if usa_ia and ORCAMENTO[lv] <= 0:
                    puladas += 1
                    print(f'{rid}: semana {n} fica para a próxima execução (limite de {SEMANAS_IA} semana(s) com IA por nível)')
                    continue
                chamadas0 = ia.CHAMADAS
                try:
                    a = antigo.get(n)
                    if a and a.get('days') and all('t_en' in d or not d.get('t') for d in a['days']):
                        w = a                                   # já traduzida (e com imagens): só falta o quiz
                        print(f'{rid}: semana {n} (só quiz)')
                    else:
                        w = semana(rid, n, js[n])
                        if not w: continue
                        print(f'{rid}: semana {n} ({sum(len(d["b"]) for d in w["days"])} blocos)')
                        traduz_semana(w)
                    if lv == 'bg': w['qz'] = 1             # Iniciantes não tem quiz: semana pronta após traduzir
                    else: quiz_semana(w, lv, antigo.get(n))
                    novas[n] = w
                except Incompleta:
                    problemas += 1
                    print(f'{rid}: semana {n} com tradução incompleta (fica para a próxima execução)', file=sys.stderr)
                except Exception:
                    problemas += 1
                    import traceback
                    print(f'{rid}: ERRO na semana {n} (pulada):', file=sys.stderr)
                    traceback.print_exc()
                if usa_ia and ia.CHAMADAS > chamadas0:
                    ORCAMENTO[lv] -= 1                          # só conta se de fato usou a IA (cache não conta)
                salva_cache(); ia.salva_quiz()
            semanas = {**antigo, **novas}
            if not semanas: continue
            sems = [semanas[k] for k in sorted(semanas)]
            nome, idade, emoji = NIVEIS[lv][:3]
            doc = {'id': rid, 'q': q, 'lv': lv, 'nivel': nome, 'idade': idade, 'emoji': emoji, 'weeks': sems,
                   'gerado': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')}
            json.dump(doc, open(f'{OUT}/{rid}.json', 'w', encoding='utf8'), ensure_ascii=False, separators=(',', ':'))
            itens[rid] = {'id': rid, 'q': q, 'lv': lv, 'nivel': nome, 'idade': idade, 'emoji': emoji,
                          'semanas': len(sems), 'file': f'data/infantil/{rid}.json'}
    # ---- limpeza: o repositório só guarda o que o app usa
    remove_nivel_legado(itens)
    remove_trimestres_antigos(itens)
    for f in OBSOLETOS:
        if os.path.exists(f): os.remove(f); print('removido (obsoleto):', f)
    ordem = sorted(itens.values(), key=lambda i: (i['q'], list(NIVEIS).index(i['lv']) if i['lv'] in NIVEIS else 9))
    json.dump({'items': ordem}, open(idx_path, 'w', encoding='utf8'), ensure_ascii=False, indent=1)
    remove_imagens_orfas()
    if problemas == 0 and puladas == 0:   # tudo pronto: apaga do cache o que não é mais usado
        salva_cache(podar=True); ia.salva_quiz(podar=True)
    print(f'índice atualizado: {len(ordem)} níveis/trimestres | imagens: {tamanho(IMG):.1f} MB | dados: {tamanho(OUT):.1f} MB')

if __name__ == '__main__':
    main()
