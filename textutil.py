"""Обработка текста: токенизация, лёгкий стемминг для русского, TF-IDF, косинусная близость."""
import math
import re
from collections import Counter

STOP = set("""
а без более бы был была были было быть в вам вас весь во вот все всего всех вы где да даже для до его ее её если есть еще ещё же за
здесь и из или им их к как ко когда кто ли либо между меня мне может мы на над надо наш не него нее неё нет ни них но ну о об однако он она
они оно от очень по под после при про с со так также такой там те тем то того тоже той только том ты у уже хотя чем что чтобы эта эти это
этот я год года году лет млн млрд трлн тыс тысяч тенге теңге казахстан казахстане казахстана казахстанцев казахстанцам казахстанцы рк
стал стала стали будет будут может могут заявил заявила рассказал рассказали сообщил сообщили новости видео фото еще один одного два три
""".split())

ENDINGS = sorted("""
ость остью ости ения ение ений ениями ениях иями ями ами ого его ому ему ыми ими ий ый ой ая яя ое ее ые ие ую юю их ых ым им ом ем
ов ев ей ам ям ах ях ию ия ья ье ьи ью ы и а я о е у ю ь ть ться тся ешь ет ют ут ат ят ил ила или ило ал ала али ался алась ались
""".split(), key=len, reverse=True)


def stem(w):
    if w.isdigit() or len(w) <= 4:
        return w
    for e in ENDINGS:
        if w.endswith(e) and len(w) - len(e) >= 4:
            return w[: -len(e)]
    return w[:8]


def tokens(text):
    text = (text or "").lower().replace("ё", "е")
    words = re.findall(r"[a-zа-яәғқңөұүһі0-9]+", text)
    return [stem(w) for w in words if (len(w) >= 3 or w.isdigit()) and w not in STOP]


def tfidf_vectors(docs):
    """docs: список списков токенов → список нормированных разреженных векторов (dict)."""
    df = Counter()
    for d in docs:
        df.update(set(d))
    n = len(docs)
    vecs = []
    for d in docs:
        tf = Counter(d)
        v = {t: (1 + math.log(c)) * math.log((n + 1) / (df[t] + 0.5)) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({t: x / norm for t, x in v.items()})
    return vecs


def cosine(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(t, 0.0) for t, x in a.items())


def add_into(acc, v, w=1.0):
    for t, x in v.items():
        acc[t] = acc.get(t, 0.0) + x * w


def normalize(v):
    norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {t: x / norm for t, x in v.items()}


def jaccard(a, b):
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a and b else 0.0
