#!/usr/bin/env python3
"""Cherche comment lire l'index d'un compteur Homerider dont la trame n'est pas en clair.

But : aider la communauté à décoder son propre compteur. Deux cas se présentent.

  * Famille A (comme le compteur de l'auteur) : l'index est EN CLAIR dans une trame LoRa émise
    ~30 s avant chaque trame Homerider. cyble2mqtt le lit déjà, rien à chercher.
  * Famille B : pas de trame LoRa. L'index est presque sûrement dans le « bloc du jour » de la
    trame Homerider (octets 170-201 du flux), sous une forme brouillée ou chiffrée. Sans la clé,
    on ne peut pas forcer un vrai chiffrement ; la seule voie réaliste est l'attaque à clair connu :
    rassembler, sur plusieurs semaines, des couples (trame du jour, index publié par le
    distributeur) et chercher la transformation qui relie les deux.

Ce script fait les deux : il décrit ce qu'il observe, et quand on lui fournit les index publiés il
lance la batterie de tests à clair connu. Il n'a besoin que de Python 3 ; la bibliothèque
`cryptography` est utilisée si elle est là, sinon les tests AES sont sautés.

Usage :
    python3 analyse_chiffrement.py frames.jsonl [releves.json]

  frames.jsonl  : produit par cyble2mqtt dans /data (une ligne JSON par trame, champ "hex").
                  À défaut, accepte le homerider_cache.jsonl de l'interface web.
  releves.json  : {"2026-11-27": 554447, ...} = index EN LITRES à 0 h, relevé sur le site de ton
                  distributeur d'eau, pour les jours capturés. C'est la vérité terrain. Plus il y a
                  de jours, mieux c'est (vise 2 à 4 semaines).

Rien n'est envoyé nulle part ; tout le calcul est local.
"""
import collections
import datetime as dt
import json
import math
import sys

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False


# --- lecture des trames -----------------------------------------------------------------------
def payload(raw):
    """Retire les 2 octets de contrôle de chaque bloc (10 puis 16) : 234 octets de flux."""
    out, i, n = bytearray(), 0, 10
    while i < len(raw):
        out += raw[i:i + n]
        i += n + 2
        n = 16
    return bytes(out)


def load(path):
    """Renvoie une liste de {date, heure, meter, relayed, s(=flux 234 o), family}."""
    out, seen = [], set()
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        o = json.loads(line)
        hexs = o.get("hex") or (o.get("hr") or {}).get("octets")
        if not hexs:
            continue
        raw = bytes.fromhex(hexs)
        s = raw if len(raw) == 234 else payload(raw)
        if len(s) < 234 or s[2:4] != b"\x53\x22":
            continue
        r = s[12:20]
        origin = bytes([r[0], r[3], r[2], r[5], r[4], r[7]]).hex()
        relayed = s[4:6] == b"\x18\xca"
        if not relayed and origin != s[4:10].hex():
            continue
        when = o.get("t") or o.get("heure")
        t = dt.datetime.fromisoformat(when) if when else None
        key = (t, origin)
        if key in seen:
            continue
        seen.add(key)
        fam = ("A" if s[23] & 15 == 8 and s[24] == 0x33
               else "B" if s[23] & 15 == 6 and (s[24] & 0x7B) == 0x03 else "?")
        out.append({"t": t, "date": t.date() if t else None, "meter": origin,
                    "relayed": relayed, "s": s, "family": fam})
    return out


# --- outils -----------------------------------------------------------------------------------
def entropy(data):
    c = collections.Counter(data)
    n = len(data)
    return -sum(v / n * math.log2(v / n) for v in c.values()) if n else 0.0


def bits_of(data):
    return [(b >> k) & 1 for b in data for k in range(7, -1, -1)]


def daily_block(s):
    """Partie du jour, figée à minuit, qui porte le relevé pour la famille B : octets 170-201."""
    return s[170:202]


# --- rapport sur une trame famille A (index déjà en clair via LoRa) ---------------------------
def report_family_a(frames):
    a = [x for x in frames if x["family"] == "A"]
    if not a:
        return
    meters = {x["meter"] for x in a}
    print(f"\n== Famille A : {len(a)} trames, {len(meters)} compteur(s)")
    print("   L'index de ces compteurs est EN CLAIR dans leur trame LoRa (émise ~30 s avant).")
    print("   cyble2mqtt la lit déjà : aucun déchiffrement nécessaire.")


# --- analyse famille B ------------------------------------------------------------------------
def structure_family_b(frames):
    b = [x for x in frames if x["family"] == "B"]
    if not b:
        print("\n== Famille B : aucune trame. (Rien à déchiffrer.)")
        return []
    per_meter = collections.defaultdict(dict)
    for x in b:
        per_meter[x["meter"]].setdefault(x["date"], daily_block(x["s"]))
    blocks = [blk for days in per_meter.values() for blk in days.values()]
    uniq = {bytes(blk) for blk in blocks}
    ent = sum(entropy(blk) for blk in uniq) / len(uniq)
    print(f"\n== Famille B : {len(b)} trames, {len(per_meter)} compteur(s), "
          f"{len(uniq)} blocs du jour distincts")
    print(f"   Bloc du jour (octets 170-201) : entropie {ent:.2f} bits/octet "
          f"({'proche de 8 = chiffrement fort' if ent > 7 else 'faible = donnée structurée, pas du bruit'}).")
    # part fixe / part variable, par compteur
    fixed, changing = [], []
    for days in per_meter.values():
        if len(days) < 2:
            continue
        vals = [int.from_bytes(days[d], "big") for d in sorted(days)]
        orx = 0
        for u, v in zip(vals, vals[1:]):
            orx |= u ^ v
        used = 0
        for v in vals:
            used |= v
        changing.append(bin(orx).count("1"))
        fixed.append(bin(used & ~orx).count("1"))
    if changing:
        print(f"   Par compteur : ~{round(sum(fixed) / len(fixed))} bits fixes (constantes du module) "
              f"et ~{round(sum(changing) / len(changing))} bits qui changent chaque jour.")
        # entropie des seuls bits variables : proche de 8 = chiffré, bas = simple code
        var_bits = []
        orx = 0
        for days in per_meter.values():
            if len(days) < 2:
                continue
            vals = [int.from_bytes(days[d], "big") for d in sorted(days)]
            for u, v in zip(vals, vals[1:]):
                orx |= u ^ v
        positions = [k for k in range(256) if orx >> k & 1]
        if positions:
            packed = bytearray()
            for blk in uniq:
                v = int.from_bytes(blk, "big")
                bitstr = [(v >> k) & 1 for k in positions]
                for i in range(0, len(bitstr) - 7, 8):
                    packed.append(sum(bitstr[i + j] << (7 - j) for j in range(8)))
            e = entropy(packed)
            print(f"   Bits variables seuls : entropie {e:.2f} bits/octet "
                  f"({'proche de 8 = la charge est bien chiffrée' if e > 7 else 'structuré = encodage simple, pas du chiffrement'}).")
    _weakness_checks(per_meter)
    return per_meter


def _weakness_checks(per_meter):
    """Faiblesses classiques d'un chiffrement, sans aucune vérité terrain. En trouver une = espoir."""
    import itertools
    hd = lambda a, b: bin(int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).count("1")
    blocks = [bytes(blk) for days in per_meter.values() for blk in days.values()]
    if len(blocks) < 4:
        return
    print("   Tests de faiblesse (sans clé) :")
    # 1) ECB : blocs ou sous-blocs de 8 octets identiques (révèle un clair répété)
    dup = len(blocks) - len(set(blocks))
    sub = collections.Counter(bytes(b[i:i + 8]) for b in blocks for i in range(0, len(b) - 7, 8))
    ecb = sum(1 for k, v in sub.items() if v > 1 and any(k))
    print(f"     ECB : {dup} bloc(s) identiques, {ecb} sous-bloc(s) de 8 o répétés "
          f"-> {'PISTE (clair répété visible)' if dup or ecb else 'rien (pas de mode ECB)'}")
    # 2) deux-temps-pad : keystream réutilisé entre compteurs le même jour
    susp = 0
    pairs = 0
    ms = {m: days for m, days in per_meter.items() if len(days) >= 2}
    for a, b in itertools.combinations(ms, 2):
        common = sorted(set(ms[a]) & set(ms[b]))
        if len(common) < 2:
            continue
        pairs += 1
        xors = [bytes(x ^ y for x, y in zip(ms[a][d], ms[b][d])) for d in common]
        if min(hd(xors[0], xors[k]) for k in range(1, len(xors))) < 20:
            susp += 1
    if pairs:
        print(f"     Keystream partagé : {susp}/{pairs} paires de compteurs suspectes "
              f"-> {'PISTE (deux-temps-pad cassable)' if susp else 'rien (keystream par compteur)'}")
    # 3) avalanche : poids du XOR d'un jour au suivant (0 = keystream fixe, moitié des bits = chiffré par bloc)
    wts = [hd(ms[m][u], ms[m][v]) for m in ms for u, v in zip(sorted(ms[m]), sorted(ms[m])[1:])]
    if wts:
        med = sorted(wts)[len(wts) // 2]
        print(f"     Avalanche jour-à-jour : {med} bits changent -> "
              f"{'keystream fixe, PISTE' if med < 8 else 'avalanche = vrai chiffrement par bloc'}")


# --- attaque à clair connu (si on a les index publiés) ----------------------------------------
def known_plaintext(per_meter, readings):
    """readings : {date -> index en litres}. Cherche une relation entre bloc et index."""
    print("\n== Attaque à clair connu (index publiés fournis)")
    pairs = []
    for meter, days in per_meter.items():
        for d, blk in days.items():
            if d in readings:
                pairs.append((meter, d, blk, readings[d]))
    print(f"   {len(pairs)} couple(s) (trame, index publié) exploitable(s).")
    if len(pairs) < 3:
        print("   Trop peu pour conclure : continue à capturer et à relever l'index chaque jour.")
        return
    found = False
    days_per_meter = max((len(d) for d in per_meter.values()), default=0)
    if days_per_meter < 8:
        print(f"   ATTENTION : au mieux {days_per_meter} jours pour un compteur. En dessous de ~10 jours,")
        print("   une corrélation peut sortir par pur hasard. Les PISTES ci-dessous sont à confirmer")
        print("   sur plus de jours avant d'y croire.")

    # 1) index (ou une fonction simple) présent tel quel à une position d'octet
    print("   [1] Recherche de l'index en clair (tous décalages, LE/BE, 2-4 octets, L/daL/dL)…")
    for width in (2, 3, 4):
        for order in ("little", "big"):
            for unit, lab in ((1, "L"), (10, "daL"), (0.1, "dL")):
                ok = []
                for meter, d, blk, idx in pairs:
                    target = round(idx / unit)
                    hit = any(int.from_bytes(blk[i:i + width], order) == target
                              for i in range(len(blk) - width + 1))
                    ok.append(hit)
                if sum(ok) >= max(3, 0.8 * len(ok)):
                    print(f"       PISTE : index en {lab}, {width} octets {order}-endian "
                          f"({sum(ok)}/{len(ok)} trames).")
                    found = True

    # 2) champ dont la variation d'un jour à l'autre suit la CONSOMMATION (= écart d'index).
    #    La conso n'est pas monotone : un champ qui la suit par hasard est bien plus improbable
    #    qu'un champ simplement croissant. On n'accepte qu'une position cohérente sur PLUSIEURS
    #    compteurs, pour écarter les coïncidences.
    print("   [2] Champ dont la variation quotidienne suit la consommation (sur ≥2 compteurs)…")
    votes = collections.Counter()
    eligible = 0
    for meter, days in per_meter.items():
        ds = sorted(d for d in days if d in readings)
        if len(ds) < 6:
            continue
        cons = [readings[ds[i + 1]] - readings[ds[i]] for i in range(len(ds) - 1)]
        if len(set(cons)) < 3:
            continue
        eligible += 1
        for width, order in ((2, "little"), (2, "big"), (1, "x")):
            for pos in range(32 - width + 1):
                vals = [int.from_bytes(days[d][pos:pos + width], "little" if order == "little" else "big")
                        for d in ds]
                dv = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
                if _spearman(_ranks(dv), _ranks(cons)) >= 0.9:
                    votes[(170 + pos, width, order)] += 1
    for (pos, width, order), n in votes.most_common():
        if n >= max(2, 0.5 * eligible):
            print(f"       PISTE : octet {pos} ({width} o {order}) suit la conso sur {n}/{eligible} compteurs.")
            found = True
    if eligible and not found:
        print(f"       Rien de cohérent sur {eligible} compteur(s) exploitable(s).")

    # 3) XOR-keystream : si cipher = clair XOR K(date), deux compteurs le même jour partagent-ils
    #    une différence constante ? (test de keystream commun par date)
    print("   [3] Keystream commun par date (deux compteurs, même jour)…")
    by_date = collections.defaultdict(list)
    for meter, d, blk, idx in pairs:
        by_date[d].append((meter, blk, idx))
    shared = 0
    for d, lst in by_date.items():
        if len(lst) >= 2:
            shared += 1
    if shared:
        print(f"       {shared} jour(s) avec ≥2 compteurs : un XOR-keystream commun laisserait "
              "la différence des blocs indépendante de la date. (Test manuel à approfondir.)")
    else:
        print("       Pas encore 2 compteurs le même jour ; capture plus large nécessaire.")

    # 4) schéma Diehl/PRIOS : LFSR 32 bits sans clé, cassé par wmbusmeters (voir en-tête du fichier).
    #    C'est LE brouillage wM-Bus sans clé le plus répandu ; à essayer en premier.
    print("   [4] Brouillage Diehl/PRIOS (LFSR 32 bits, clés par défaut connues)…")
    # un vrai schéma Diehl fait sortir le marqueur 0x4B sur PRESQUE TOUTES les trames pour une
    # même combinaison clé+seed ; un seul succès isolé est une coïncidence (1 chance sur 256).
    combo = collections.Counter()
    for meter, d, blk, idx in pairs:
        for ci, out in enumerate(_diehl_lfsr_block(blk)):
            if out and out[0] == 0x4B:
                combo[ci] += 1
    best = max(combo.values()) if combo else 0
    if best >= max(4, 0.8 * len(pairs)):
        print(f"       PISTE FORTE : marqueur PRIOS 0x4B sur {best}/{len(pairs)} trames → schéma Diehl, "
              "utilise wmbusmeters (driver izar).")
        found = True
    else:
        print(f"       Marqueur PRIOS au mieux sur {best}/{len(pairs)} trames (hasard) : "
              "ce n'est pas le brouillage Diehl/PRIOS.")

    # 5) AES avec clés candidates : la sortie devient-elle structurée ?
    if HAS_CRYPTO:
        print("   [5] Déchiffrement AES avec clés candidates (entropie de la sortie)…")
        base = entropy(b"".join(blk for _, _, blk, _ in pairs))
        best = _aes_trials(pairs)
        print(f"       Entropie du bloc brut {base:.2f}. Meilleure clé candidate : "
              f"{best[1]:.2f} bits/octet ({best[0]}).")
        if best[1] < base - 0.5:
            print("       → sortie plus structurée : PISTE à creuser avec cette clé.")
        else:
            print("       → aucune clé candidate ne structure la sortie (AES simple écarté).")
    else:
        print("   [5] AES sauté (pip install cryptography pour l'activer).")

    if not found:
        print("\n   Bilan : aucune des attaques sans clé ne fonctionne. Le relevé est chiffré.")
        print("   Pistes restantes, hors de ce script :")
        print("     - demander la clé wM-Bus de TON compteur au distributeur (Birdz / ta régie) ;")
        print("       elle ne déverrouille que ton compteur, mais c'est la voie la plus sûre ;")
        print("     - wmbusmeters (github.com/wmbusmeters/wmbusmeters) : si un pilote HomeRider")
        print("       apparaît un jour, il ira là ; voir l'issue #2069 pour s'y retrouver à plusieurs ;")
        print("     - mutualiser des couples (trame, index publié) de plusieurs compteurs du même")
        print("       réseau : le conteneur (format du bloc) est commun à tout le parc, seule la")
        print("       charge est chiffrée ; avec assez de données on peut au moins identifier")
        print("       l'algorithme, à défaut de la clé.")


# --- brouillage Diehl/PRIOS (LFSR 32 bits, implémentation de wmbusmeters, GPL-3.0) -------------
# Reproduit src/manufacturer_specificities.cc de wmbusmeters (Jacek Tomasiak, Vincent Privat).
# Méthode de rétro-ingénierie d'origine : Erwan Martin, https://zewaren.net/wmbus-izar-meter.html
_PRIOS_KEYS = (0xDFD109E8, 0xB71F0AE8)   # convertKey des deux clés par défaut PRIOS


def _diehl_lfsr(raw, key, seeds):
    key &= 0xFFFFFFFF
    for off in seeds:
        if off + 4 <= len(raw):
            key = (key ^ int.from_bytes(raw[off:off + 4], "big")) & 0xFFFFFFFF
    size = len(raw) - 15
    if size <= 0:
        return b""
    out = bytearray(size)
    for i in range(size):
        for _ in range(8):
            bit = ((key >> 1) & 1) ^ ((key >> 2) & 1) ^ ((key >> 11) & 1) ^ ((key >> 31) & 1)
            key = ((key << 1) | bit) & 0xFFFFFFFF
        out[i] = raw[i + 15] ^ (key & 0xFF)
    return bytes(out)


def _diehl_lfsr_block(blk):
    """Essaie le LFSR Diehl sur un bloc, avec les deux clés par défaut et plusieurs seeds plausibles."""
    for key in _PRIOS_KEYS:
        for seeds in ([2, 6, 10], [], [0, 4, 8]):
            yield _diehl_lfsr(blk, key, seeds)


def _ranks(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0] * len(v)
    for j, i in enumerate(order):
        r[i] = j
    return r


def _spearman(a, b):
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    sa = sum((x - ma) ** 2 for x in a) ** 0.5
    sb = sum((y - mb) ** 2 for y in b) ** 0.5
    return abs(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)) if sa and sb else 0.0


def _aes_trials(pairs):
    base_blocks = [bytes(blk) for _, _, blk, _ in pairs][:40]
    best = ("aucune", 9.0)
    for meter, d, blk, idx in pairs[:1]:
        a = bytes.fromhex(meter)
    for name, key in {
        "clé zéro": bytes(16),
        "adresse ×2": None,                # dépend du compteur, traité plus bas
        "0x22 ×16": bytes([0x22] * 16),
    }.items():
        outs = []
        for (meter, d, blk, idx) in pairs[:40]:
            k = key if key else (bytes.fromhex(meter) + bytes.fromhex(meter))[:16]
            data = bytes(blk[:32])
            try:
                c = Cipher(algorithms.AES(k), modes.ECB()).decryptor()
                outs.append(c.update(data) + c.finalize())
            except Exception:
                pass
        if outs:
            e = entropy(b"".join(outs))
            if e < best[1]:
                best = (name, e)
    return best


# --- principal --------------------------------------------------------------------------------
def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    frames = load(sys.argv[1])
    if not frames:
        sys.exit("Aucune trame Homerider valide dans " + sys.argv[1])
    print(f"{len(frames)} trames chargées "
          f"({sum(x['family'] == 'A' for x in frames)} famille A, "
          f"{sum(x['family'] == 'B' for x in frames)} famille B, "
          f"{sum(x['family'] == '?' for x in frames)} indéterminées).")
    report_family_a(frames)
    per_meter = structure_family_b(frames)
    readings = {}
    if len(sys.argv) > 2:
        raw = json.load(open(sys.argv[2]))
        for k, v in raw.items():
            try:
                readings[dt.date.fromisoformat(k)] = int(v)
            except (ValueError, TypeError):
                pass
    if per_meter and readings:
        known_plaintext(per_meter, readings)
    elif per_meter:
        print("\n   Fournis les index publiés (releves.json) pour lancer l'attaque à clair connu.")


if __name__ == "__main__":
    main()
