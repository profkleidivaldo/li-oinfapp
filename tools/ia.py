#!/usr/bin/env python3
"""IA gratuita do Groq (modelo gpt-oss) usada pelo gerador:
  - traduzir os textos para o português das crianças;
  - criar o QUIZ e a MISSÃO de cada dia (gamificação).

Precisa do segredo GROQ_API_KEY (Settings → Secrets and variables → Actions). Sem ele, nada disso roda
e o resto do app funciona do mesmo jeito (só não terá quizzes).

A chave fica só no GitHub: o app que as crianças abrem nunca recebe a chave.
"""
import collections, hashlib, json, os, random, re, sys, time, unicodedata, urllib.error, urllib.request

GROQ_KEY = os.environ.get('GROQ_API_KEY', '').strip()
GROQ_URL = os.environ.get('GROQ_URL', 'https://api.groq.com/openai/v1').rstrip('/')
GROQ_MODELOS = [m.strip() for m in os.environ.get('GROQ_MODEL', 'openai/gpt-oss-120b,openai/gpt-oss-20b').split(',') if m.strip()]
PAUSA = float(os.environ.get('PAUSA_IA', '4'))   # segundos entre pedidos (o plano grátis limita pedidos por minuto)
ATIVA = bool(GROQ_KEY)
QUIZ_FILE = 'data/infantil/_quiz.json'

_falhas = 0
CHAMADAS = 0          # quantos pedidos ao Groq foram feitos nesta execução
_avisou = False
_quiz = None
USADOS_QUIZ = set()


class Cota(Exception):
    pass


def disponivel():
    """False quando a IA desistiu nesta execução (cota do dia ou erros seguidos)."""
    return ATIVA and _falhas < 3


# ------------------------------------------------------------------ chamada ao Groq
def _req(body, tries=4):
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(f'{GROQ_URL}/chat/completions', data=json.dumps(body).encode(), headers={
                'Content-Type': 'application/json', 'Authorization': 'Bearer ' + GROQ_KEY, 'User-Agent': 'licao-infantil'})
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read().decode('utf8'))
        except urllib.error.HTTPError as e:
            msg = e.read().decode('utf8', 'ignore')[:500]
            if e.code == 429:
                if re.search(r'per day|\bTPD\b|\bRPD\b', msg, re.I):
                    raise Cota(msg)                          # a cota do dia acabou
                m = re.search(r'try again in\s*([\d.]+)\s*(ms|s|m)\b', msg)
                esp = float(m.group(1)) * {'ms': .001, 's': 1, 'm': 60}[m.group(2)] if m else 20 * (i + 1)
                err = 'HTTP 429'
                time.sleep(min(max(esp + 1, 3), 90))
                continue
            if e.code in (400, 401, 403, 404, 413, 422):
                raise RuntimeError(f'HTTP {e.code}: {msg}')
            err = f'HTTP {e.code}: {msg}'
            time.sleep(5 * (i + 1))
        except Exception as ex:
            err = repr(ex)
            time.sleep(5 * (i + 1))
    raise RuntimeError(err)


def gera(texto, sistema):
    """Pergunta ao Groq e devolve o JSON respondido (dict), ou None se falhar."""
    global _falhas, _avisou, CHAMADAS
    if not ATIVA:
        return None
    if _falhas >= 3:
        if not _avisou:
            print('  IA indisponível agora (cota/erros); o que faltar será feito na próxima execução.', file=sys.stderr)
            _avisou = True
        return None
    CHAMADAS += 1
    for m in GROQ_MODELOS:
        body = {'model': m, 'temperature': 0.3, 'max_completion_tokens': 8000,
                'response_format': {'type': 'json_object'},
                'messages': [{'role': 'system', 'content': sistema}, {'role': 'user', 'content': texto}]}
        if 'gpt-oss' in m:
            body['reasoning_effort'] = 'low'
        try:
            try:
                j = _req(body)
            except RuntimeError as e:
                if 'HTTP 400' not in str(e):
                    raise
                body.pop('reasoning_effort', None); body.pop('response_format', None)   # parâmetro não aceito: tenta simples
                j = _req(body)
            time.sleep(PAUSA)
            txt = (j['choices'][0]['message'].get('content') or '').strip()
            txt = re.sub(r'^```(?:json)?\s*|\s*```$', '', txt)
            try:
                res = json.loads(txt)
            except ValueError:
                res = json.loads(re.search(r'\{.*\}', txt, re.S).group(0))
            _falhas = 0
            return res
        except (Cota, RuntimeError) as e:
            print(f'  IA: modelo {m} falhou:', str(e)[:160], file=sys.stderr)
            continue
        except (KeyError, IndexError, ValueError, TypeError, AttributeError) as e:
            print(f'  IA: resposta inesperada de {m}:', repr(e)[:120], file=sys.stderr)
            break
    _falhas += 1
    return None


# ------------------------------------------------------------------ quiz e missão do dia
def _toks(s):
    s = unicodedata.normalize('NFKD', s.lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.findall(r'[a-z0-9]+', s)

SIS_QUIZ = (
    "Você cria um quiz e uma missão para crianças da Escola Sabatina (igreja adventista), em português do Brasil. "
    "Use SOMENTE o que está no texto da lição recebido; não invente fatos nem nomes. Linguagem simples, positiva e carinhosa, para crianças de {idade}. "
    "Crie {n} perguntas de múltipla escolha, cada uma com {o} alternativas curtas e exatamente UMA correta, sem pegadinhas, "
    "e uma explicação de UMA frase que ajude a criança a lembrar da história. Varie a posição da alternativa correta. "
    "Crie também UMA missão prática para hoje: uma ação simples, segura e bondosa que a criança pode fazer, ligada à lição "
    "(ex.: orar por alguém, ajudar em casa, contar a história a alguém), com no máximo 140 caracteres, começando com um verbo no imperativo. "
    'Responda SOMENTE com JSON: {{"perguntas":[{{"p":"...","o":["..."],"c":0,"e":"..."}}],"missao":"..."}} '
    "onde c é o índice (a partir de 0) da alternativa correta."
)

def cache_quiz():
    global _quiz
    if _quiz is None:
        try:
            _quiz = json.load(open(QUIZ_FILE, encoding='utf8'))
        except Exception:
            _quiz = {}
    return _quiz

def salva_quiz(podar=False):
    c = cache_quiz()
    if podar:
        for k in [k for k in c if k not in USADOS_QUIZ]:
            del c[k]
    os.makedirs(os.path.dirname(QUIZ_FILE), exist_ok=True)
    json.dump(c, open(QUIZ_FILE, 'w', encoding='utf8'), ensure_ascii=False, separators=(',', ':'))

def _valida(r, texto, n):
    """Aceita só perguntas bem formadas e ligadas ao texto; embaralha as alternativas de forma estável."""
    if not isinstance(r, dict) or not isinstance(r.get('perguntas'), list):
        return None
    base = set(_toks(texto))
    qs = []
    for q in r['perguntas']:
        try:
            p = str(q['p']).strip()
            ops = [str(x).strip() for x in q['o']]
            c = int(q['c'])
            e = str(q.get('e') or '').strip()
        except Exception:
            continue
        if not (8 <= len(p) <= 220) or not (2 <= len(ops) <= 4) or not (0 <= c < len(ops)):
            continue
        if any((not x) or len(x) > 90 for x in ops) or len({x.lower() for x in ops}) != len(ops):
            continue
        # a resposta certa (ou a pergunta) precisa ter alguma palavra que aparece na lição
        if not any((t in base) for t in _toks(ops[c]) + _toks(p) if len(t) >= 4 or t.isdigit()):
            continue
        ordem = list(range(len(ops)))
        random.Random(hashlib.sha1(p.encode()).hexdigest()).shuffle(ordem)
        qs.append({'p': p, 'o': [ops[i] for i in ordem], 'c': ordem.index(c), 'e': e[:200]})
    return qs[:n]

def quiz_dia(texto, idade, n=3, o=3):
    """{'q': [...perguntas...], 'm': 'missão'} para o texto de um dia, ou None (sem chave/cota/texto curto)."""
    if not ATIVA or len(texto) < 250:
        return None
    texto = texto[:4500]
    chave = hashlib.sha1(f'{idade}|{n}|{o}|{texto}'.encode()).hexdigest()[:20]
    USADOS_QUIZ.add(chave)
    c = cache_quiz()
    if chave in c:
        return c[chave] or None
    r = gera('TEXTO DA LIÇÃO:\n' + texto, SIS_QUIZ.format(idade=idade, n=n, o=o))
    if r is None:
        return None                                     # sem resposta: não guarda, tenta de novo na próxima execução
    qs = _valida(r, texto, n)
    missao = str(r.get('missao') or '').strip() if isinstance(r, dict) else ''
    if not (8 <= len(missao) <= 160) or re.search(r'https?:|www\.', missao):
        missao = ''
    res = {'q': qs, 'm': missao} if qs else {}
    c[chave] = res
    return res or None
