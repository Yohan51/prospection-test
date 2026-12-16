"""Sublime Toit – synchro : serveur du Raspberry Pi pour la plateforme et sa carte de prospection.

Même principe que « Carte – synchro » : chaque appareil dépose son état complet sous son propre nom,
récupère ceux des autres et fait la fusion lui-même (fiche par fiche, la plus récente gagne).
Rien n'est jamais écrasé par un autre appareil.

Deux espaces séparés :
  /pf/...     la plateforme (prospects, RDV, R1, chantiers…)
  /carte/...  la carte de prospection intégrée (portes, rues, salons…)

Accès : chaque personne a son code personnel (en-tête X-Code), enregistré haché dans comptes.json
(outil : comptes.py). Le serveur n'écoute que sur la machine elle-même : Tailscale le publie en https
pour les seuls appareils du réseau privé.
"""
import email, email.header, email.utils, hashlib, hmac, imaplib, json, os, re, tarfile, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = '1.20.0'
DATA = os.environ.get('SUBLIME_DATA', '/var/lib/sublime-synchro')
COMPTES = os.path.join(DATA, 'comptes.json')
HOTE = os.environ.get('SUBLIME_HOTE', '127.0.0.1')
PORT = int(os.environ.get('SUBLIME_PORT', '8787'))
ID_OK = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
# Seules adresses ouvertes à un compte « relais » (téléphone qui envoie les SMS) : rien d'autre, ni lecture ni écriture
RELAIS_OK = re.compile(r'^/pf/sms/(md/(cle|tel/[A-Za-z0-9_-]{1,80}|texte/[A-Za-z0-9_-]{1,80})|envoye/[A-Za-z0-9_-]{1,80}|suivant|file)$')
MAX_ETAT = 60 * 1024 * 1024
MAX_PHOTO = 12 * 1024 * 1024
ESPACES = {'pf': 'sublime-toit', 'carte': 'carte-prospection'}
TYPES = {b'\xff\xd8': ('jpg', 'image/jpeg'), b'\x89P': ('png', 'image/png'), b'RI': ('webp', 'image/webp'), b'%P': ('pdf', 'application/pdf')}
for e in ESPACES:
    os.makedirs(os.path.join(DATA, e, 'etats'), exist_ok=True)
    os.makedirs(os.path.join(DATA, e, 'photos'), exist_ok=True)


# ── Comptes ──────────────────────────────────────────────
def hacher(code, sel=None):
    sel = sel or os.urandom(16).hex()
    h = hashlib.pbkdf2_hmac('sha256', code.encode('utf-8'), bytes.fromhex(sel), 120000).hex()
    return f'pbkdf2${sel}${h}'


def code_ok(code, empreinte):
    try:
        _, sel, h = empreinte.split('$')
    except ValueError:
        return False
    return hmac.compare_digest(hacher(code, sel).split('$')[2], h)


_cache_comptes = {'mtime': None, 'liste': []}
_cache_codes = {}   # code → (mtime, compte) : évite de recalculer le hachage à chaque requête


def comptes():
    try:
        m = os.path.getmtime(COMPTES)
    except OSError:
        return []
    if _cache_comptes['mtime'] != m:
        try:
            with open(COMPTES, encoding='utf-8') as f:
                _cache_comptes['liste'] = json.load(f).get('comptes', [])
        except (OSError, ValueError):
            _cache_comptes['liste'] = []
        _cache_comptes['mtime'] = m
        _cache_codes.clear()
    return [c for c in _cache_comptes['liste'] if c.get('actif', True)]


def compte_du_code(code):
    if not code or len(code) > 200:
        return None
    liste = comptes()
    cle = hashlib.sha256(code.encode('utf-8')).hexdigest()
    if cle in _cache_codes and _cache_codes[cle][0] == _cache_comptes['mtime']:
        return _cache_codes[cle][1]
    for c in liste:
        if code_ok(code, c.get('code', '')):
            _cache_codes[cle] = (_cache_comptes['mtime'], c)
            return c
    return None


# Trop d'essais de code faux depuis la même adresse : pause de 5 minutes
_echecs, _verrou = {}, threading.Lock()


def bloque(ip):
    with _verrou:
        t = [x for x in _echecs.get(ip, []) if x > time.time() - 300]
        _echecs[ip] = t
        return len(t) >= 8


def noter_echec(ip):
    with _verrou:
        _echecs.setdefault(ip, []).append(time.time())


# ── Données ──────────────────────────────────────────────
def ecrire(chemin, contenu):
    tmp = chemin + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(contenu)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, chemin)


def sans_sms_passes(etat):
    """Carte : retire des listes « SMS à envoyer » les rendez-vous passés ou à moins d'une heure."""
    items = etat.get('smsAFaire') if isinstance(etat, dict) else None
    if not isinstance(items, list):
        return etat
    limite, garder = time.time() + 3600, []
    for it in items:
        try:
            if it.get('fin'):
                t = datetime.fromisoformat(it['fin'].replace('Z', '+00:00')).timestamp()
            else:
                t = datetime.strptime(it['rdv'], '%Y-%m-%d %H:%M').replace(tzinfo=timezone.utc).timestamp() - 2 * 3600
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if t > limite:
            garder.append(it)
    etat['smsAFaire'] = garder
    return etat


# ── Périmètre par rôle ───────────────────────────────────
# La direction reçoit tout. Les autres ne reçoivent que ce qui les concerne :
#   commercial : ses prospects (et ceux de ses RDV et tâches), leurs RDV et chantiers, les leads entrants qui lui
#                sont attribués, ses tâches ; ni trésorerie, ni charges, ni encaissements.
#   technique  : tous les chantiers et les prospects liés, ses tâches et RDV.
#   opérateur  : les chantiers où il est affecté (sans montant ni coût), ses tâches et RDV.
# À l'envoi, un appareil hors direction ne peut modifier ou supprimer que des fiches de son périmètre.
COLS_PF = ('LEADS', 'RDVS', 'CHANTIERS', 'CHARGES', 'ENCAISSEMENTS', 'ENTRANTS', 'TACHES')
MASQUES = {'operateur': {'CHANTIERS': ('montantHT', 'coutMateriel')}}
_cache_etats, _verrou_etats = {}, threading.Lock()


def lire_etats_pf():
    """→ [(appareil, etat, mtime)] des états de la plateforme, relus seulement s'ils ont changé."""
    dossier = os.path.join(DATA, 'pf', 'etats')
    out, vus = [], set()
    with _verrou_etats:
        for f in sorted(os.listdir(dossier)):
            if not f.endswith('.json'):
                continue
            p = os.path.join(dossier, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            cle = (st.st_mtime_ns, st.st_size)
            vus.add(f)
            if f not in _cache_etats or _cache_etats[f][0] != cle:
                try:
                    with open(p, encoding='utf-8') as fh:
                        e = json.load(fh)
                except (OSError, ValueError):
                    continue
                _cache_etats[f] = (cle, e if isinstance(e, dict) else {}, st.st_mtime)
            out.append((f[:-5], _cache_etats[f][1], _cache_etats[f][2]))
        for f in set(_cache_etats) - vus:
            del _cache_etats[f]
    return out


def proprietaire(appareil, etat):
    par = etat.get('par')
    if isinstance(par, str) and par:
        return par
    m = re.match(r'^pf-([A-Za-z0-9_]+)-[a-z0-9]+$', appareil)
    return m.group(1) if m else None


def union_pf(etats, sauf=None):
    """Version la plus récente de chaque fiche, tous appareils confondus (sauf un), fiches supprimées retirées."""
    u, suppr = {c: {} for c in COLS_PF}, {}
    for app, e, _ in etats:
        if app == sauf:
            continue
        for s in e.get('SUPPR') or []:
            if isinstance(s, dict) and s.get('col') in u:
                k = (s['col'], str(s.get('id')))
                suppr[k] = max(suppr.get(k, 0), s.get('maj') or 0)
        for col in COLS_PF:
            for r in e.get(col) or []:
                if isinstance(r, dict) and r.get('id') is not None:
                    k = str(r['id'])
                    if k not in u[col] or (r.get('maj') or 0) > (u[col][k].get('maj') or 0):
                        u[col][k] = r
    for (col, k), maj in suppr.items():
        if k in u[col] and (u[col][k].get('maj') or 0) <= maj:
            del u[col][k]
    return u


def perimetre(c, u):
    """→ {col: identifiants visibles} pour ce compte ; None = tout (direction)."""
    role, moi = c.get('role'), c['id']
    if role == 'direction':
        return None
    sid = lambda x: None if x is None else str(x)
    v = {col: set() for col in COLS_PF}
    v['TACHES'] = {k for k, r in u['TACHES'].items() if moi in (r.get('pour'), r.get('par'))}
    leads = {sid(u['TACHES'][k].get('leadId')) for k in v['TACHES']}
    v['RDVS'] = {k for k, r in u['RDVS'].items() if r.get('commercialId') == moi}
    if role == 'commercial':
        siens = {k for k, r in u['LEADS'].items() if moi in (r.get('commercialId'), r.get('commercialId2'))}
        leads |= siens
        v['RDVS'] |= {k for k, r in u['RDVS'].items() if sid(r.get('leadId')) in siens}
        v['ENTRANTS'] = {k for k, r in u['ENTRANTS'].items() if r.get('attribueA') == moi}
        v['CHANTIERS'] = {k for k, r in u['CHANTIERS'].items() if sid(r.get('leadId')) in siens}
    elif role == 'technique':
        v['CHANTIERS'] = set(u['CHANTIERS'])
    elif role == 'operateur':
        v['CHANTIERS'] = {k for k, r in u['CHANTIERS'].items() if moi in (r.get('operateurIds') or [])}
    leads |= {sid(u['RDVS'][k].get('leadId')) for k in v['RDVS']}
    if role == 'technique':
        leads |= {sid(u['CHANTIERS'][k].get('leadId')) for k in v['CHANTIERS']}
    v['LEADS'] = {k for k in leads if k in u['LEADS']}
    return v


def masquer(role, col, r):
    champs = MASQUES.get(role, {}).get(col)
    return {k: x for k, x in r.items() if k not in champs} if champs else r


def nom_de(c):
    return str(c.get('nom') or c['id']).strip().lower()


def etat_pour(c, e, vis):
    """Copie d'un état d'appareil réduite au périmètre du compte."""
    role, out = c.get('role'), {}
    for k, x in e.items():
        if k in COLS_PF:
            out[k] = [masquer(role, k, r) for r in (x or []) if isinstance(r, dict) and str(r.get('id')) in vis[k]]
        elif k == 'PILOTAGE':
            out[k] = {g: x[g] for g in ('rgpd', 'relances') if isinstance(x, dict) and g in x}
        elif k == 'JOURNAL':
            out[k] = [j for j in (x or []) if isinstance(j, dict) and str(j.get('who', '')).strip().lower() == nom_de(c)]
        elif k in ('smsAFaire', 'agendaRdv'):
            continue
        else:
            out[k] = x
    return out


def controler_envoi(c, e, appareil):
    """État déposé par un compte hors direction : ne garde que ce qu'il a le droit de modifier."""
    role, moi = c.get('role'), c['id']
    u = union_pf(lire_etats_pf(), sauf=appareil)
    vis = perimetre(c, u)
    for col in COLS_PF:
        garde = []
        for r in e.get(col) or []:
            if not isinstance(r, dict) or r.get('id') is None:
                continue
            k = str(r['id'])
            if k in u[col] and k not in vis[col]:
                continue                                   # fiche de quelqu'un d'autre : ignorée
            champs = MASQUES.get(role, {}).get(col)
            if champs:                                     # champs masqués : on remet la valeur connue du serveur
                r = {x: y for x, y in r.items() if x not in champs}
                if k in u[col]:
                    r.update({x: u[col][k][x] for x in champs if x in u[col][k]})
            garde.append(r)
        e[col] = garde
    def suppr_ok(s):
        k = str(s.get('id'))
        if k not in u[s['col']]:
            return True                                    # déjà supprimée ailleurs, ou jamais envoyée
        if k not in vis[s['col']]:
            return False
        # Un prospect vu seulement par une tâche ou un RDV : consultable, pas supprimable
        return s['col'] != 'LEADS' or role != 'commercial' or moi in (u['LEADS'][k].get('commercialId'), u['LEADS'][k].get('commercialId2'))
    e['SUPPR'] = [s for s in e.get('SUPPR') or [] if isinstance(s, dict) and s.get('col') in u and suppr_ok(s)]
    for k in ('PILOTAGE', 'STAGES', 'MAJ_GLOBAL'):
        e.pop(k, None)
    e['JOURNAL'] = [j for j in e.get('JOURNAL') or [] if isinstance(j, dict) and str(j.get('who', '')).strip().lower() == nom_de(c)]
    e['smsAFaire'] = [x for x in e.get('smsAFaire') or [] if isinstance(x, dict) and x.get('pour') == moi]
    e['agendaRdv'] = [x for x in e.get('agendaRdv') or [] if isinstance(x, dict) and x.get('pour') == moi]
    return e


def norm_doublon(x):
    return re.sub(r'[^a-z0-9@.]', '', re.sub(r'\s+', '', str(x or '').lower()))


def chercher_doublon(q):
    """Anti-doublon pour qui ne voit pas tous les prospects : dit seulement qui suit déjà ce client, jamais sa fiche."""
    t, m, a, v = (norm_doublon(q.get(k)) for k in ('tel', 'email', 'adresse', 'ville'))
    nv = norm_doublon(q.get('nom')) + v
    noms = {x['id']: x.get('nom', x['id']) for x in comptes()}
    for r in union_pf(lire_etats_pf())['LEADS'].values():
        if r.get('anonymise'):
            continue
        crit = ('téléphone' if t and norm_doublon(r.get('tel')) == t else
                'e-mail' if m and norm_doublon(r.get('email')) == m else
                'adresse' if a and v and norm_doublon(r.get('adresse')) == a and norm_doublon(r.get('ville')) == v else
                'nom + ville' if nv and norm_doublon(r.get('nom')) + norm_doublon(r.get('ville')) == nv else None)
        if crit:
            return {'doublon': True, 'critere': crit, 'suiviPar': noms.get(r.get('commercialId'), 'un collègue'), 'id': r.get('id')}
    return {'doublon': False}


def etat_source(pour):
    """État le plus récent qui contient forcément tout ce qui concerne cette personne : le sien ou celui d'un
    appareil de la direction (None = l'équipe entière : direction seulement). À défaut, le plus récent tout court."""
    roles = {x['id']: x.get('role') for x in comptes()}
    etats = lire_etats_pf()
    ok = [x for x in etats if (proprietaire(x[0], x[1]) == pour and pour is not None)
          or roles.get(proprietaire(x[0], x[1])) == 'direction']
    choix = ok or etats
    return max(choix, key=lambda x: x[2])[1] if choix else {}


# ── Relais SMS ───────────────────────────────────────────
# La plateforme publique, dans son état, la liste « smsAFaire » (confirmations, rappels de la veille).
# Le téléphone de chaque personne (raccourci iPhone, MacroDroid) demande « le SMS suivant » qui lui revient,
# l'envoie, puis le déclare envoyé : le registre commun empêche tout double envoi.
PARIS = ZoneInfo('Europe/Paris')
REGISTRE = os.path.join(DATA, 'pf', 'sms-envoyes.json')
_verrou_sms = threading.Lock()


def lire_registre():
    try:
        with open(REGISTRE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def date_iso(x):
    try:
        d = datetime.fromisoformat(str(x).replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=PARIS)
    except ValueError:
        return None


def heures_ok(maintenant):
    """Pas de SMS aux clients la nuit : de 8 h à 20 h 30 (heure de Paris)."""
    h = maintenant.astimezone(PARIS)
    return (8, 0) <= (h.hour, h.minute) <= (20, 30)


def pour_sms(c):
    """Pour qui ce compte envoie-t-il les SMS ? Un compte « relais » : les personnes listées (ou toute l'équipe) ;
    sinon la personne elle-même."""
    if c.get('role') == 'relais':
        p = c.get('pour') or []
        return None if p == 'tous' or 'tous' in p else set(p)
    return {c['id']}


def file_sms(pour):
    """SMS à envoyer maintenant pour ces personnes (ensemble d'identifiants, ou None = toute l'équipe),
    d'après l'état de plateforme le plus récent."""
    if isinstance(pour, str):
        pour = {pour}
    # Chaque personne : sa liste vient de son propre appareil ou de la direction, les seuls qui voient tous ses RDV
    personnes = pour if pour is not None else {x['id'] for x in comptes() if x.get('role') != 'relais'}
    items = []
    for p in sorted(personnes):
        items += [it for it in (etat_source(p).get('smsAFaire') or []) if isinstance(it, dict) and it.get('pour') == p]
    maintenant, reg, out = datetime.now(timezone.utc), lire_registre(), []
    if not heures_ok(maintenant):
        return []
    for it in items:
        if not isinstance(it, dict) or (pour is not None and it.get('pour') not in pour) or not ID_OK.match(str(it.get('k', ''))) or it['k'] in reg:
            continue
        apres, rdv = date_iso(it.get('apres', '')), date_iso(it.get('rdv', ''))
        if not rdv or rdv <= maintenant + timedelta(hours=2 if it.get('requiert') else 1):
            continue                      # rendez-vous passé ou trop proche
        if apres and apres > maintenant:
            continue                      # pas encore l'heure (rappel : à partir de 16 h la veille)
        req = it.get('requiert')
        if req and not it.get('confirmeManuel'):
            conf = reg.get(req)
            if not conf or (date_iso(conf.get('le', '')) or maintenant) > maintenant - timedelta(hours=12):
                continue                  # rappel seulement si la confirmation est partie depuis au moins 12 h
        if not it.get('tel') or not it.get('texte'):
            continue
        out.append({'k': it['k'], 'tel': it['tel'], 'texte': it['texte']})
    return out


def noter_envoye(k, par):
    with _verrou_sms:
        reg = lire_registre()
        if k not in reg:
            reg[k] = {'le': datetime.now(timezone.utc).isoformat(), 'par': par}
        limite = datetime.now(timezone.utc) - timedelta(days=90)
        reg = {c: v for c, v in reg.items() if (date_iso(v.get('le', '')) or limite) >= limite}
        ecrire(REGISTRE, json.dumps(reg, ensure_ascii=False).encode('utf-8'))


# ── Agenda par abonnement ────────────────────────────────
# Chaque personne a une adresse d'agenda secrète (…/pf/agenda/<id>-<jeton>.ics) : son iPhone, son Mac ou
# Google Agenda s'y abonnent et reçoivent tout seuls ses rendez-vous, mises à jour et annulations comprises.
SECRET_F = os.path.join(DATA, 'secret.key')


def secret():
    try:
        with open(SECRET_F, 'rb') as f:
            k = f.read()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    k = os.urandom(32)
    ecrire(SECRET_F, k)
    os.chmod(SECRET_F, 0o600)
    return k


def jeton(ident):
    return hmac.new(secret(), ('agenda|' + ident).encode(), hashlib.sha256).hexdigest()[:32]


def ics_echap(t):
    return str(t or '').replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,').replace('\r\n', '\\n').replace('\n', '\\n')


def ics_plier(ligne):
    b, out, cour = ligne.encode('utf-8'), [], b''
    i = 0
    while i < len(b):
        lim = 75 if not out else 74
        j = min(i + lim - len(cour), len(b))
        while j < len(b) and (b[j] & 0xC0) == 0x80:   # ne pas couper un caractère accentué
            j -= 1
        out.append((b' ' if out else b'') + b[i:j])
        i = j
    return b'\r\n'.join(out).decode('utf-8') if out else ''


def ics_date(iso):
    d = date_iso(iso)
    return d.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ') if d else None


def rdv_agenda(pour=None):
    """RDV publiés par l'état le plus récent qui voit tout ce qui concerne cette personne (None = toute l'équipe)."""
    evs = etat_source(pour).get('agendaRdv') or []
    return [e for e in evs if isinstance(e, dict) and (pour is None or e.get('pour') == pour)]


DOUBLON = timedelta(minutes=15)


def invitations(ident):
    """Débuts des invitations (réunions avec invités) des agendas perso de cette personne : un RDV de l'appli qui tombe
    à la même heure est la même chose (ex. invitation Google envoyée par David, puis R1 saisi dans l'appli)."""
    maint = datetime.now(timezone.utc)
    out = []
    for a in lire_perso().get(ident, []):
        try:
            with _verrou_perso:
                texte = charger_agenda(a)
            out += [x['debut'].astimezone(timezone.utc) for x in evenements_ics(texte, maint - timedelta(days=60), maint + timedelta(days=400))
                    if x.get('invite') and not x['journee']]
        except Exception:
            pass
    return out


def deja_invite(debut_iso, invits):
    d = date_iso(debut_iso)
    return bool(d) and any(abs(d.astimezone(timezone.utc) - i) <= DOUBLON for i in invits)


def agenda_ics(c, equipe):
    evs = rdv_agenda(None if equipe else c['id'])
    invits = invitations(c['id'])
    noms = {x['id']: x.get('nom', x['id']) for x in comptes()}
    maint = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    lignes = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Sublime Toit//Plateforme//FR', 'CALSCALE:GREGORIAN', 'METHOD:PUBLISH',
              'X-WR-CALNAME:' + ics_echap('Sublime Toit – ' + ('équipe' if equipe else 'mes RDV')), 'X-WR-TIMEZONE:Europe/Paris',
              'REFRESH-INTERVAL;VALUE=DURATION:PT15M', 'X-PUBLISHED-TTL:PT15M']
    for e in evs:
        if not isinstance(e, dict) or (not equipe and e.get('pour') != c['id']):
            continue
        deb, fin = ics_date(e.get('debut')), ics_date(e.get('fin'))
        if not deb or not fin or not ID_OK.match(str(e.get('uid', ''))):
            continue
        titre = e.get('titre', 'Rendez-vous')
        if equipe and e.get('pour') != c['id']:
            titre += ' (' + noms.get(e.get('pour'), e.get('pour') or '?').split(' ')[0] + ')'
        jour = str(e.get('journee') or '')
        if not jour and deja_invite(e.get('debut'), invits):
            continue                    # déjà dans l'agenda perso sous forme d'invitation : pas de doublon sur le téléphone
        if re.match(r'^\d{4}-\d{2}-\d{2}$', jour):
            # Rappel : journée entière, ne bloque pas l'agenda, alerte à 9 h le jour même
            j = datetime.strptime(jour, '%Y-%m-%d')
            quand = ['DTSTART;VALUE=DATE:' + j.strftime('%Y%m%d'), 'DTEND;VALUE=DATE:' + (j + timedelta(days=1)).strftime('%Y%m%d'), 'TRANSP:TRANSPARENT']
            alerte = 'TRIGGER:PT9H'
        else:
            quand = ['DTSTART:' + deb, 'DTEND:' + fin, 'TRANSP:OPAQUE']
            alerte = 'TRIGGER:-PT1H'
        lignes += ['BEGIN:VEVENT', 'UID:%s@sublime-toit' % e['uid'], 'DTSTAMP:' + maint] + quand + [
                   'SUMMARY:' + ics_echap(titre), 'LOCATION:' + ics_echap(e.get('lieu')), 'DESCRIPTION:' + ics_echap(e.get('notes')),
                   'STATUS:CONFIRMED']
        if not e.get('fait'):
            lignes += ['BEGIN:VALARM', 'ACTION:DISPLAY', alerte, 'DESCRIPTION:' + ics_echap(titre), 'END:VALARM']
        lignes.append('END:VEVENT')
    lignes.append('END:VCALENDAR')
    return ('\r\n'.join(ics_plier(l) for l in lignes) + '\r\n').encode('utf-8')


# ── Suivi RH (direction seulement) ───────────────────────
# Trames et comptes rendus d'entretiens individuels. Fichier à part, lisible par le seul compte du Pi (chmod 600),
# jamais mis dans l'état synchronisé : seuls les comptes « direction » le lisent ou l'écrivent, par /pf/rh.
RH = os.path.join(DATA, 'rh.json')
_verrou_rh = threading.Lock()
MAX_RH = 3 * 1024 * 1024


def lire_rh():
    try:
        with open(RH, encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    return {'trames': d.get('trames') or [], 'entretiens': d.get('entretiens') or []}


def fusion_rh(a, b):
    """Union par identifiant ; à identifiant égal, la version la plus récente (maj) l'emporte. Une suppression est
    une fiche marquée « supprime » : elle reste, pour que les autres appareils l'apprennent."""
    out = {}
    for col in ('trames', 'entretiens'):
        m = {}
        for r in list(a.get(col) or []) + list(b.get(col) or []):
            if not isinstance(r, dict) or not re.match(r'^[\w-]{1,40}$', str(r.get('id', ''))):
                continue
            x = m.get(r['id'])
            if not x or (r.get('maj') or 0) > (x.get('maj') or 0):
                m[r['id']] = r
        out[col] = sorted(m.values(), key=lambda r: str(r.get('id')))
    return out


# ── Coffre-fort numérique (fiches de paie, contrats…) ─────
# Un dossier par personne : coffre/<id>/ (droits 700) avec les fichiers (600) et index.json.
# La direction dépose et supprime ; chaque personne ne lit que son propre coffre. Rien ne passe par la synchro.
COFFRE = os.path.join(DATA, 'coffre')
TYPES_DOC = ('paie', 'contrat', 'attestation', 'autre')
MAX_DOC = 15 * 1024 * 1024
_verrou_coffre = threading.Lock()


def type_fichier(b):
    if b[:4] == b'%PDF':
        return 'application/pdf', 'pdf'
    if b[:3] == b'\xff\xd8\xff':
        return 'image/jpeg', 'jpg'
    if b[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png', 'png'
    return None, None


def dossier_coffre(pid):
    if not ID_OK.match(pid or '') or not any(c['id'] == pid and c.get('role') != 'relais' for c in comptes()):
        return None
    d = os.path.join(COFFRE, pid)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(COFFRE, 0o700)
    return d


def index_coffre(d):
    return lire_json(os.path.join(d, 'index.json'), [])


def ecrire_index(d, idx):
    f = os.path.join(d, 'index.json')
    ecrire(f, json.dumps(idx, ensure_ascii=False).encode('utf-8'))
    os.chmod(f, 0o600)


# ── Leads entrants reçus par e-mail (IMAP) ───────────────
# Le Pi lit un dossier (libellé Gmail « Leads ») d'une boîte, avec un mot de passe d'application. Il ne modifie rien
# dans la boîte (lecture seule) et retient le dernier message lu. Chaque e-mail devient un lead « à traiter » que les
# appareils de la direction récupèrent par /pf/leads puis partagent par la synchro habituelle.
LEADS_CFG = os.path.join(DATA, 'leads-mail.json')
LEADS_F = os.path.join(DATA, 'leads-recus.json')
IMAP_HOTE = os.environ.get('SUBLIME_IMAP', 'imap.gmail.com')
IMAP_PORT = int(os.environ.get('SUBLIME_IMAP_PORT', '993'))
_verrou_leads = threading.Lock()
_reveil_leads = threading.Event()
CHAMPS_LEAD = [
    ('prenom', r'pr[ée]nom|first ?name'),
    ('nomF', r'nom de famille|last ?name|surname'),
    ('nom', r'nom(?: complet| et pr[ée]nom)?|pr[ée]nom et nom|full ?name|name|client|soci[ée]t[ée]|raison sociale'),
    ('tel', r't[ée]l[ée]?(?:phone)?|portable|mobile|num[ée]ro(?: de t[ée]l[ée]phone)?|phone(?: ?number)?|gsm'),
    ('email', r'e-?mail|courriel|adresse (?:e-?mail|mail|[ée]lectronique)|mail'),
    ('cp', r'code postal|cp|zip|post ?code|code_postal'),
    ('ville', r'ville|commune|city|localit[ée]'),
    ('adresse', r'adresse(?: du chantier| postale)?|address|street|rue'),
    ('source', r'source|origine|provenance'),
    ('message', r'message|demande|votre (?:demande|message|projet)|projet|commentaires?|description|pr[ée]cisions?|travaux(?: souhait[ée]s)?|besoin'),
]


def lire_json(chemin, defaut):
    try:
        with open(chemin, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return defaut


def entete(m, nom):
    v = m.get(nom)
    if not v:
        return ''
    try:
        return str(email.header.make_header(email.header.decode_header(v))).strip()
    except Exception:
        return str(v).strip()


def texte_mail(m):
    """Le texte d'un e-mail : la partie text/plain, sinon le HTML sans balises."""
    plain, html = None, None
    for part in (m.walk() if m.is_multipart() else [m]):
        if part.get_content_maintype() == 'multipart' or part.get('Content-Disposition', '').startswith('attachment'):
            continue
        try:
            t = part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8', 'replace')
        except Exception:
            continue
        if part.get_content_type() == 'text/plain' and plain is None and t.strip():
            plain = t
        elif part.get_content_type() == 'text/html' and html is None:
            html = t
    if plain is None and html:
        h = re.sub(r'(?is)<(script|style).*?</\1>', ' ', html)
        h = re.sub(r'(?i)<br\s*/?>|</(p|div|tr|li|h\d)>', '\n', h)
        h = re.sub(r'(?i)</t[dh]>', ' : ', h)
        h = re.sub(r'<[^>]+>', ' ', h)
        import html as _h
        plain = _h.unescape(h)
    t = (plain or '').replace('\r\n', '\n').replace('\xa0', ' ')
    t = re.sub(r'[ \t]+', ' ', t)
    return re.sub(r'\n\s*\n+', '\n\n', t).strip()


def champ_de(libelle):
    lib = re.sub(r'[*\s]+$', '', libelle.strip().lower().replace('_', ' '))
    for k, motif in CHAMPS_LEAD:
        if re.fullmatch(motif, lib):
            return k
    return None


def analyser_mail(m):
    """E-mail → lead. Comprend les e-mails « Libellé : valeur » (Google Form via le script fourni, formulaires de site,
    connecteurs Facebook) ; à défaut, l'expéditeur et le texte deviennent le lead."""
    sujet, txt = entete(m, 'Subject'), texte_mail(m)
    brut_bas = (txt + ' ' + entete(m, 'From')).lower()
    # pied de page des envois automatiques (désinscription, « vous recevez cet e-mail… ») et réponses citées : retirés
    txt = re.split(r'(?im)^\s*(?:-{2,}\s*$|_{5,}|you received this email|vous (?:recevez|avez re[çc]u) cet e-?mail|unsubscribe\b|se d[ée]sinscrire|'
                   r'envoy[ée] depuis mon|sent from my|le .{5,60} a [ée]crit ?:|on .{5,80} wrote:)', txt)[0].strip()
    exp_nom, exp_mail = email.utils.parseaddr(entete(m, 'Reply-To') or entete(m, 'From'))
    d, autres, cour = {}, [], None
    for ligne in txt.split('\n'):
        mm = re.match(r"^\s*[-•*]?\s*([A-Za-zÀ-ÿ'’ ()/_-]{2,45}?)\s*[:：]\s*(.*)$", ligne)
        k = champ_de(mm.group(1)) if mm else None
        if mm and (k or len(mm.group(1).split()) <= 5) and not re.match(r'^\s*(https?|le \d|on \w+ \d)', ligne, re.I):
            val = re.sub(r'\s*:\s*$', '', mm.group(2).strip())
            if k:
                cour = k
                if val:
                    d[k] = (d[k] + ' ' + val).strip() if k == 'message' and d.get(k) else (d.get(k) or val)
                else:
                    d.setdefault(k, '')
            else:
                cour = None
                if val and not re.fullmatch(r'date|heure|token|unsubscribe|lien|url|id|form ?id|page|submitted|envoy[ée] le',
                                            mm.group(1).strip().lower().replace('_', ' ')):
                    autres.append('%s : %s' % (mm.group(1).strip(), val))
        elif cour == 'message' and ligne.strip():
            d['message'] = (d.get('message', '') + '\n' + ligne.strip()).strip()
        elif not ligne.strip():
            cour = None if cour != 'message' else cour
    structure = any(d.get(k) for k in ('nom', 'nomF', 'tel', 'email'))
    if not structure:
        d['message'] = ((sujet + '\n\n') if sujet else '') + txt[:2500]
        d.setdefault('email', exp_mail)
        nomx = re.sub(r'\s*\(.*?\)\s*', ' ', exp_nom or '').strip()
        d.setdefault('nom', nomx or exp_mail)
        tel = re.search(r'(?:\+33\s?|0)[1-9](?:[\s.-]?\d{2}){4}', txt)
        if tel:
            d['tel'] = tel.group(0)
    if autres:
        d['message'] = ((d.get('message') or '') + '\n\n' + '\n'.join(autres)).strip()
    if not d.get('nom'):
        d['nom'] = ' '.join(x for x in (d.get('prenom'), d.get('nomF')) if x) or d.get('email') or d.get('tel') or 'Sans nom'
    src = (d.pop('source', '') + ' ' + sujet + (' site' if re.search(r'lovable|wix|wordpress|webflow|formspree|action on sublime', brut_bas) else '')).lower()
    d['source'] = ('instagram' if 'instagram' in src else 'facebook' if re.search(r'facebook|meta|\bfb\b', src)
                   else 'site' if re.search(r'site|formulaire|form|google', src) else 'mail')
    mid = entete(m, 'Message-ID') or (sujet + entete(m, 'Date'))
    try:
        recu = email.utils.parsedate_to_datetime(entete(m, 'Date')).astimezone(timezone.utc)
    except Exception:
        recu = datetime.now(timezone.utc)
    lead = {k: str(d.get(k) or '')[:3000 if k == 'message' else 200].strip() for k in ('nom', 'prenom', 'nomF', 'tel', 'email', 'adresse', 'cp', 'ville', 'message', 'source')}
    lead.update({'id': 8 * 10 ** 15 + int(hashlib.sha1(mid.encode('utf-8', 'replace')).hexdigest()[:12], 16) % 10 ** 14,
                 'recu': recu.isoformat().replace('+00:00', 'Z'), 'sujet': sujet[:200]})
    return lead


def relever_leads():
    """Lit les nouveaux messages du dossier configuré. Retourne l'état (dernier passage, erreur, nombre)."""
    cfg = lire_json(LEADS_CFG, {})
    with _verrou_leads:
        base = lire_json(LEADS_F, {'leads': [], 'etat': {}})
        etat = base.setdefault('etat', {})
        if not (cfg.get('actif') and cfg.get('adresse') and cfg.get('mdp')):
            return etat
        etat['dernier'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        try:
            imap = imaplib.IMAP4_SSL(IMAP_HOTE, IMAP_PORT, timeout=30)
            try:
                imap.login(cfg['adresse'], cfg['mdp'])
                dossier = cfg.get('dossier') or 'Leads'
                typ, info = imap.select('"%s"' % dossier.replace('"', ''), readonly=True)
                if typ != 'OK':
                    raise RuntimeError('Dossier « %s » introuvable dans la boîte' % dossier)
                typ, uv = imap.response('UIDVALIDITY')
                uidv = (uv and uv[0] and uv[0].decode()) or ''
                dernier = base.get('dernier_uid', 0) if base.get('uidvalidity') == uidv else None
                if dernier is None:            # premier passage : les 3 derniers jours seulement
                    depuis = (datetime.now() - timedelta(days=3)).strftime('%d-%b-%Y')
                    typ, r = imap.uid('SEARCH', None, 'SINCE', depuis)
                    dernier = 0
                else:
                    typ, r = imap.uid('SEARCH', None, 'UID', '%d:*' % (dernier + 1))
                uids = sorted(int(x) for x in (r[0].split() if r and r[0] else []) if int(x) > dernier)[:50]
                connus, nouveaux = {l['id'] for l in base['leads']}, 0
                for uid in uids:
                    typ, msg = imap.uid('FETCH', str(uid), '(BODY.PEEK[])')
                    brut = next((x[1] for x in (msg or []) if isinstance(x, tuple)), None)
                    if brut:
                        lead = analyser_mail(email.message_from_bytes(brut))
                        if lead['id'] not in connus:
                            base['leads'].append(lead)
                            connus.add(lead['id'])
                            nouveaux += 1
                    dernier = max(dernier, uid)
                base['uidvalidity'], base['dernier_uid'] = uidv, dernier
                etat.update({'erreur': '', 'ok': etat['dernier'], 'nouveaux': nouveaux})
            finally:
                try:
                    imap.logout()
                except Exception:
                    pass
        except imaplib.IMAP4.error as e:
            m = str(e)
            etat['erreur'] = ('Identifiants refusés : vérifiez l’adresse et le mot de passe d’application'
                              if re.search(r'AUTHENTICATIONFAILED|Invalid credentials|LOGIN', m, re.I) else 'Erreur IMAP : ' + m[:200])
        except Exception as e:
            etat['erreur'] = str(e)[:200] or e.__class__.__name__
        # copie de transit seulement : les appareils de la direction récupèrent les leads en quelques minutes
        limite = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        base['leads'] = [l for l in base['leads'] if l.get('recu', '') >= limite][-500:]
        ecrire(LEADS_F, json.dumps(base, ensure_ascii=False).encode('utf-8'))
        os.chmod(LEADS_F, 0o600)
        return etat


def boucle_leads():
    while True:
        try:
            relever_leads()
        except Exception:
            pass
        _reveil_leads.wait(120)
        _reveil_leads.clear()


# ── Agendas perso (iCloud, Google, Outlook…) ─────────────
# Chaque personne enregistre ici le lien d'abonnement (.ics) de ses agendas personnels. Le lien reste sur le Pi :
# il n'est jamais synchronisé vers les autres appareils. Le Pi relit chaque agenda au plus tous les quarts d'heure.
# La direction voit les agendas de toute l'équipe ; chacun choisit si elle voit « Occupé » ou le titre.
try:
    from dateutil.rrule import rrulestr
except ImportError:                     # sans python3-dateutil : seule la 1re occurrence des événements répétés
    rrulestr = None
PERSO = os.path.join(DATA, 'agendas-perso.json')
PERSO_CACHE = os.path.join(DATA, 'agendas-perso')
os.makedirs(PERSO_CACHE, exist_ok=True)
PARIS = ZoneInfo('Europe/Paris')
_verrou_perso = threading.Lock()
_etat_perso = {}                        # id d'agenda → {maj, erreur, n}


def lire_perso():
    try:
        with open(PERSO, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def url_agenda(u):
    u = str(u or '').strip()
    if u.lower().startswith('webcal://'):
        u = 'https://' + u[9:]
    if os.environ.get('SUBLIME_TEST_HTTP') and u.startswith('http://127.0.0.1:'):
        return u                        # essais automatiques uniquement
    if not re.match(r'^https://[^\s/]+\.[^\s/]+/\S*$', u) or len(u) > 2000:
        return None
    return u


def charger_agenda(a, forcer=False):
    """Contenu .ics de l'agenda (copie locale de moins de 15 min, sinon relu en ligne)."""
    f = os.path.join(PERSO_CACHE, a['id'] + '.ics')
    frais = os.path.exists(f) and time.time() - os.path.getmtime(f) < 900
    if not frais or forcer:
        try:
            req = urllib.request.Request(a['url'], headers={'User-Agent': 'Mozilla/5.0 (Sublime Toit agenda)', 'Accept': 'text/calendar,*/*'})
            with urllib.request.urlopen(req, timeout=12) as r:
                corps = r.read(8 * 1024 * 1024 + 1)
            if len(corps) > 8 * 1024 * 1024 or b'BEGIN:VCALENDAR' not in corps[:4096].upper():
                raise ValueError('ce lien ne renvoie pas un agenda (.ics)')
            ecrire(f, corps)
            _etat_perso[a['id']] = {'maj': time.time(), 'erreur': ''}
        except Exception as e:   # réseau, lien expiré… : on garde la dernière copie
            msg = str(getattr(e, 'reason', '') or e)[:160]
            _etat_perso[a['id']] = {'maj': os.path.getmtime(f) if os.path.exists(f) else 0, 'erreur': msg or 'injoignable'}
    try:
        with open(f, encoding='utf-8', errors='replace') as fh:
            return fh.read()
    except OSError:
        return ''


def ics_lignes(texte):
    lignes = []
    for l in texte.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if l[:1] in (' ', '\t') and lignes:
            lignes[-1] += l[1:]
        elif l:
            lignes.append(l)
    return lignes


def ics_valeur(v):
    return v.replace('\\n', '\n').replace('\\N', '\n').replace('\\,', ',').replace('\\;', ';').replace('\\\\', '\\')


def ics_quand(params, v):
    """→ (datetime aware, journée entière ?)"""
    v = v.strip()
    if params.get('VALUE') == 'DATE' or re.match(r'^\d{8}$', v):
        return datetime.strptime(v[:8], '%Y%m%d').replace(tzinfo=PARIS), True
    if v.endswith('Z'):
        return datetime.strptime(v[:15], '%Y%m%dT%H%M%S').replace(tzinfo=timezone.utc), False
    tz = PARIS
    if params.get('TZID'):
        try:
            tz = ZoneInfo(params['TZID'].strip('"'))
        except Exception:
            tz = PARIS                  # fuseau Windows ou inconnu : heure de Paris
    return datetime.strptime(v[:15], '%Y%m%dT%H%M%S').replace(tzinfo=tz), False


def ics_duree(v):
    m = re.match(r'^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$', v.strip())
    if not m:
        return None
    sg, w, d, h, mi, se = m.groups()
    t = timedelta(weeks=int(w or 0), days=int(d or 0), hours=int(h or 0), minutes=int(mi or 0), seconds=int(se or 0))
    return -t if sg == '-' else t


def evenements_ics(texte, debut, fin):
    """Événements (occurrences des répétitions comprises) qui touchent [debut, fin[."""
    evts, bloc = [], None
    for l in ics_lignes(texte):
        if l == 'BEGIN:VEVENT':
            bloc = {'EXDATE': []}
            continue
        if l == 'END:VEVENT':
            if bloc:
                evts.append(bloc)
            bloc = None
            continue
        if bloc is None or ':' not in l:
            continue
        tete, _, val = l.partition(':')
        nom, *ps = tete.split(';')
        params = dict(x.split('=', 1) for x in ps if '=' in x)
        nom = nom.upper()
        if nom in ('DTSTART', 'DTEND', 'RECURRENCE-ID'):
            try:
                bloc[nom] = ics_quand(params, val)
            except ValueError:
                pass
        elif nom == 'EXDATE':
            for x in val.split(','):
                try:
                    bloc['EXDATE'].append(ics_quand(params, x)[0])
                except ValueError:
                    pass
        elif nom in ('ORGANIZER', 'ATTENDEE'):
            bloc['INVITE'] = True       # réunion avec invités (invitation reçue ou envoyée)
        elif nom in ('SUMMARY', 'LOCATION', 'UID', 'RRULE', 'DURATION', 'STATUS', 'TRANSP'):
            bloc[nom] = ics_valeur(val) if nom in ('SUMMARY', 'LOCATION') else val.strip()
    # Occurrences modifiées (RECURRENCE-ID) : remplacent l'occurrence d'origine
    remplace = {(e.get('UID'), e['RECURRENCE-ID'][0].astimezone(timezone.utc)) for e in evts if 'RECURRENCE-ID' in e}
    out = []
    for e in evts:
        if 'DTSTART' not in e or e.get('STATUS', '').upper() == 'CANCELLED' or (str(e.get('UID', '')).endswith('@sublime-toit') or re.match(r'^st[0-9a-f]{30}@google\.com$', str(e.get('UID', '')))):
            continue                    # annulé, ou un RDV de la plateforme elle-même (abonnement « Sublime Toit »)
        d0, journee = e['DTSTART']
        if 'DTEND' in e:
            duree = e['DTEND'][0] - d0
        else:
            duree = ics_duree(e.get('DURATION', '')) or (timedelta(days=1) if journee else timedelta(0))
        if duree <= timedelta(0):
            duree = timedelta(days=1) if journee else timedelta(minutes=30)
        if not journee and e.get('TRANSP', '').upper() == 'TRANSPARENT':
            continue                    # marqué « disponible » : ne bloque pas
        debuts = [d0]
        if e.get('RRULE') and 'RECURRENCE-ID' not in e:
            if rrulestr:
                try:
                    regle = e['RRULE']
                    if journee or d0.tzinfo is not None:
                        # dateutil veut UNTIL dans le même genre de date que DTSTART
                        regle = re.sub(r'UNTIL=(\d{8})(?:T\d{6}Z?)?', lambda m: 'UNTIL=' + m.group(1) + 'T235959', regle) if journee else \
                            re.sub(r'UNTIL=(\d{8}T\d{6})(?!Z)', r'UNTIL=\1Z', regle)
                    base = d0.replace(tzinfo=None) if journee else d0
                    r = rrulestr(regle, dtstart=base, ignoretz=False)
                    lo, hi = debut - duree, fin
                    if journee:
                        lo, hi = lo.replace(tzinfo=None), hi.replace(tzinfo=None)
                    debuts = [x.replace(tzinfo=PARIS) if journee else x for x in r.between(lo, hi, inc=True)]
                except Exception:
                    debuts = [d0]
        exclus = {x.astimezone(timezone.utc) for x in e['EXDATE']}
        for d in debuts:
            du = d.astimezone(timezone.utc)
            if e.get('RRULE') and (du in exclus or (e.get('UID'), du) in remplace):
                continue
            f = d + duree
            if f <= debut or d >= fin:
                continue
            out.append({'uid': e.get('UID', ''), 'debut': d, 'fin': f, 'journee': journee,
                        'titre': e.get('SUMMARY', '') or '(sans titre)', 'lieu': e.get('LOCATION', ''), 'invite': bool(e.get('INVITE'))})
    return out


def evenements_perso(c, debut, fin, forcer=False):
    tout, erreurs = [], []
    voir_tous = c.get('role') == 'direction'
    for ident, agendas in lire_perso().items():
        if ident != c['id'] and not voir_tous:
            continue
        for a in agendas:
            with _verrou_perso:
                texte = charger_agenda(a, forcer)
            et = _etat_perso.get(a['id'], {})
            if et.get('erreur'):
                erreurs.append({'pour': ident, 'agenda': a.get('nom', ''), 'erreur': et['erreur']})
            details = ident == c['id'] or a.get('voir') == 'details'
            try:
                liste = evenements_ics(texte, debut, fin)
            except Exception as e:
                erreurs.append({'pour': ident, 'agenda': a.get('nom', ''), 'erreur': 'agenda illisible'})
                liste = []
            for x in liste:
                tout.append({'id': hashlib.sha1(('%s|%s|%s' % (a['id'], x['uid'], x['debut'].isoformat())).encode()).hexdigest()[:16],
                             'pour': ident, 'agenda': a.get('nom', ''), 'journee': x['journee'],
                             'debut': x['debut'].astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
                             'fin': x['fin'].astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
                             'jour': x['debut'].astimezone(PARIS).strftime('%Y-%m-%d') if x['journee'] else '',
                             'jourFin': (x['fin'].astimezone(PARIS) - timedelta(seconds=1)).strftime('%Y-%m-%d') if x['journee'] else '',
                             'titre': x['titre'] if details else 'Occupé', 'lieu': x['lieu'] if details else '', 'prive': not details,
                             'invite': x.get('invite', False)})
    tout.sort(key=lambda x: x['debut'])
    return tout, erreurs


def mes_agendas(c):
    return [{'id': a['id'], 'nom': a.get('nom', ''), 'url': a['url'], 'voir': a.get('voir', 'occupe'),
             'maj': _etat_perso.get(a['id'], {}).get('maj') or (os.path.getmtime(os.path.join(PERSO_CACHE, a['id'] + '.ics'))
                                                                   if os.path.exists(os.path.join(PERSO_CACHE, a['id'] + '.ics')) else 0),
             'erreur': _etat_perso.get(a['id'], {}).get('erreur', '')} for a in lire_perso().get(c['id'], [])]


# ── Envoi des RDV vers Google Agenda ─────────────────────
# Une fois l'accès Google configuré (identifiant OAuth du projet Google Cloud, saisi par la direction), chaque personne
# autorise l'appli : le Pi crée dans son compte un agenda « Sublime Toit » et y recopie ses RDV (créés, déplacés, supprimés).
# Autorisation limitée aux agendas créés par l'appli (scope calendar.app.created) : rien d'autre n'est lu ni modifié.
GOOGLE = os.path.join(DATA, 'google.json')
G_API = os.environ.get('SUBLIME_GOOGLE_API', '').rstrip('/')       # essais automatiques seulement
G_AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
G_TOKEN = (G_API or 'https://oauth2.googleapis.com') + '/token'
G_REVOKE = (G_API or 'https://oauth2.googleapis.com') + '/revoke'
G_CAL = (G_API or 'https://www.googleapis.com') + '/calendar/v3'
G_SCOPE = 'https://www.googleapis.com/auth/calendar.app.created'
_verrou_g = threading.RLock()
_reveil_g = threading.Event()
_jetons_g = {}                           # compte → (jeton d'accès, expiration)


def lire_g():
    try:
        with open(GOOGLE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def ecrire_g(d):
    ecrire(GOOGLE, json.dumps(d, ensure_ascii=False, indent=1).encode('utf-8'))
    os.chmod(GOOGLE, 0o600)


def etat_g(state):
    """state OAuth signé : compte + expiration (15 min)."""
    return hmac.new(secret(), ('google|' + state).encode(), hashlib.sha256).hexdigest()[:24]


def g_requete(methode, url, corps=None, jeton=None, form=False):
    data, entetes = None, {'User-Agent': 'SublimeToit/' + VERSION}
    if corps is not None:
        if form:
            data = urllib.parse.urlencode(corps).encode()
            entetes['Content-Type'] = 'application/x-www-form-urlencoded'
        else:
            data = json.dumps(corps).encode()
            entetes['Content-Type'] = 'application/json'
    if jeton:
        entetes['Authorization'] = 'Bearer ' + jeton
    req = urllib.request.Request(url, data=data, headers=entetes, method=methode)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            b = r.read()
            return r.status, (json.loads(b) if b else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b'{}')
        except ValueError:
            return e.code, {}


def g_jeton(ident, cfg, compte):
    j = _jetons_g.get(ident)
    if j and j[1] > time.time() + 60:
        return j[0]
    code, r = g_requete('POST', G_TOKEN, {'client_id': cfg['clientId'], 'client_secret': cfg['secret'],
                                          'refresh_token': compte['refresh'], 'grant_type': 'refresh_token'}, form=True)
    if code != 200 or 'access_token' not in r:
        raise RuntimeError('autorisation Google refusée ou expirée : reconnectez Google Agenda' if r.get('error') == 'invalid_grant'
                           else 'Google répond %s (%s)' % (code, r.get('error_description') or r.get('error') or ''))
    _jetons_g[ident] = (r['access_token'], time.time() + int(r.get('expires_in', 3600)))
    return r['access_token']


def g_corps(e):
    jour = str(e.get('journee') or '')
    corps = {'summary': e.get('titre') or 'Rendez-vous', 'location': e.get('lieu') or '', 'description': e.get('notes') or '',
             'status': 'confirmed', 'reminders': {'useDefault': False, 'overrides': []}}
    if re.match(r'^\d{4}-\d{2}-\d{2}$', jour):
        fin = (datetime.strptime(jour, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
        corps.update(start={'date': jour}, end={'date': fin}, transparency='transparent')
    else:
        corps.update(start={'dateTime': e['debut'], 'timeZone': 'Europe/Paris'}, end={'dateTime': e['fin'], 'timeZone': 'Europe/Paris'},
                     transparency='opaque')
        if not e.get('fait'):
            corps['reminders']['overrides'] = [{'method': 'popup', 'minutes': 60}]
    return corps


def g_id(uid):
    return 'st' + hashlib.sha1(uid.encode()).hexdigest()[:30]     # caractères admis par Google (0-9 a-v)


def synchro_google(ident):
    """Recopie les RDV de la personne dans son agenda Google « Sublime Toit ». → nombre de changements."""
    with _verrou_g:
        d = lire_g()
        cfg, compte = d.get('config') or {}, (d.get('comptes') or {}).get(ident)
        if not cfg.get('clientId') or not compte or not compte.get('refresh'):
            return 0
        try:
            jeton = g_jeton(ident, cfg, compte)
            cal = compte.get('agenda')
            if cal:
                code, _ = g_requete('GET', '%s/calendars/%s' % (G_CAL, urllib.parse.quote(cal, safe='')), jeton=jeton)
                if code == 404:                 # agenda supprimé dans Google : on le recrée
                    cal, compte['faits'] = None, {}
            if not cal:
                code, r = g_requete('POST', G_CAL + '/calendars', {'summary': 'Sublime Toit', 'timeZone': 'Europe/Paris',
                                                                      'description': 'Rendez-vous de la plateforme Sublime Toit (mis à jour automatiquement).'}, jeton=jeton)
                if code != 200 or not r.get('id'):
                    raise RuntimeError('création de l’agenda Google impossible (%s)' % code)
                cal, compte['agenda'], compte['faits'] = r['id'], r['id'], {}
            base = '%s/calendars/%s/events' % (G_CAL, urllib.parse.quote(cal, safe=''))
            voulus = {}
            for e in rdv_agenda(ident):
                if e.get('pour') == ident and ID_OK.match(str(e.get('uid', ''))) and (e.get('journee') or (e.get('debut') and e.get('fin'))):
                    voulus[e['uid']] = g_corps(e)
            faits, n = compte.setdefault('faits', {}), 0
            for uid, corps in voulus.items():
                h = hashlib.sha1(json.dumps(corps, sort_keys=True).encode()).hexdigest()[:16]
                if faits.get(uid) == h:
                    continue
                gid = g_id(uid)
                code, _ = g_requete('PUT', '%s/%s' % (base, gid), corps, jeton=jeton)
                if code == 404:
                    code, _ = g_requete('POST', base, dict(corps, id=gid), jeton=jeton)
                if code not in (200, 201):
                    raise RuntimeError('Google refuse un rendez-vous (%s)' % code)
                faits[uid] = h
                n += 1
            for uid in [u for u in faits if u not in voulus]:
                code, _ = g_requete('DELETE', '%s/%s' % (base, g_id(uid)), jeton=jeton)
                if code not in (200, 204, 404, 410):
                    raise RuntimeError('Google refuse une suppression (%s)' % code)
                del faits[uid]
                n += 1
            compte.update(erreur='', synchro=time.time(), n=len(faits))
        except Exception as e:
            compte['erreur'] = str(e)[:200]
            n = 0
        d = lire_g()                              # relu : une déconnexion a pu arriver entre-temps
        if ident in (d.get('comptes') or {}):
            d['comptes'][ident] = compte
            ecrire_g(d)
        return n


def boucle_google():
    while True:
        _reveil_g.wait(300)                      # toutes les 5 min, ou peu après un envoi d'état
        if _reveil_g.is_set():
            _reveil_g.clear()
            time.sleep(15)                       # on laisse les envois groupés se terminer
        for ident in list((lire_g().get('comptes') or {}).keys()):
            try:
                synchro_google(ident)
            except Exception:
                pass


# ── Météo du secteur (MET Norway, licence CC BY 4.0 : usage commercial permis, source citée) ──
# Le Pi interroge le service pour tout le monde (identification et cache demandés par MET Norway), au plus une fois
# par heure, et renvoie un résumé par jour : icône, températures, pluie, probabilité, rafales.
METEO_LIEU = (48.983, 4.333)                     # Saint-Martin-sur-le-Pré
METEO_UA = 'SublimeToit-plateforme/1.0 (+https://sublime-toit.fr; changuion.yohan@sublime-toit.fr)'
_meteo = {'le': 0, 'expire': 0, 'donnees': None, 'modifie': None}
_meteo_verrou = threading.Lock()


def meteo_symbole(code):
    c = (code or '').split('_')[0]
    for cle, ico, lib in (('thunder', '⛈️', 'Orage'), ('snow', '🌨️', 'Neige'), ('sleet', '🌨️', 'Neige fondue'),
                          ('heavyrain', '🌧️', 'Forte pluie'), ('showers', '🌦️', 'Averses'), ('lightrain', '🌦️', 'Pluie faible'),
                          ('rain', '🌧️', 'Pluie'), ('fog', '🌫️', 'Brouillard'), ('partlycloudy', '⛅', 'Éclaircies'),
                          ('fair', '🌤️', 'Plutôt beau'), ('clearsky', '☀️', 'Ensoleillé'), ('cloudy', '☁️', 'Couvert')):
        if cle in c:
            return ico, lib
    return '·', ''


def resumer_meteo(j):
    """Prévisions MET Norway (pas horaire puis 6 h) → un résumé par jour, heure de Paris."""
    from zoneinfo import ZoneInfo
    paris, jours = ZoneInfo('Europe/Paris'), {}
    for t in (j.get('properties') or {}).get('timeseries') or []:
        try:
            dt = datetime.fromisoformat(t['time'].replace('Z', '+00:00')).astimezone(paris)
        except (KeyError, ValueError):
            continue
        iso, d = dt.date().isoformat(), t.get('data') or {}
        inst = (d.get('instant') or {}).get('details') or {}
        j1, j6 = d.get('next_1_hours') or {}, d.get('next_6_hours') or {}
        x = jours.setdefault(iso, {'tx': None, 'tn': None, 'mm': 0.0, 'pp': 0, 'raf': 0.0, 'sym': None, 'h': 99})
        temp = inst.get('air_temperature')
        if temp is not None:
            x['tx'] = temp if x['tx'] is None else max(x['tx'], temp)
            x['tn'] = temp if x['tn'] is None else min(x['tn'], temp)
        x['raf'] = max(x['raf'], (inst.get('wind_speed_of_gust') or inst.get('wind_speed') or 0) * 3.6)
        suite = j1 if j1 else j6
        det = suite.get('details') or {}
        x['mm'] += det.get('precipitation_amount') or 0
        x['pp'] = max(x['pp'], det.get('probability_of_precipitation') or 0)
        sym = (suite.get('summary') or {}).get('symbol_code')
        if sym and abs(dt.hour - 12) < x['h']:          # le ciel de la mi-journée résume la journée
            x['sym'], x['h'] = sym, abs(dt.hour - 12)
    out = {}
    for iso, x in jours.items():
        if x['tx'] is None:
            continue
        ico, lib = meteo_symbole(x['sym'])
        out[iso] = {'ico': ico, 'lib': lib, 'tx': round(x['tx']), 'tn': round(x['tn']), 'mm': round(x['mm'], 1),
                    'pp': round(x['pp']), 'raf': round(x['raf']), 'orage': 'thunder' in (x['sym'] or '')}
    return out


def meteo_secteur():
    with _meteo_verrou:
        if _meteo['donnees'] is not None and time.time() < max(_meteo['expire'], _meteo['le'] + 1800):
            return _meteo['donnees']
        url = 'https://api.met.no/weatherapi/locationforecast/2.0/complete?lat=%.4f&lon=%.4f' % METEO_LIEU
        req = urllib.request.Request(url, headers={'User-Agent': METEO_UA, 'Accept-Encoding': 'gzip'})
        if _meteo['modifie']:
            req.add_header('If-Modified-Since', _meteo['modifie'])
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                brut = r.read()
                if r.headers.get('Content-Encoding') == 'gzip':
                    import gzip
                    brut = gzip.decompress(brut)
                _meteo['donnees'] = resumer_meteo(json.loads(brut))
                _meteo['modifie'] = r.headers.get('Last-Modified')
                try:
                    from email.utils import parsedate_to_datetime
                    _meteo['expire'] = parsedate_to_datetime(r.headers.get('Expires')).timestamp()
                except (TypeError, ValueError):
                    _meteo['expire'] = time.time() + 3600
        except urllib.error.HTTPError as e:
            if e.code != 304:
                _meteo['erreur'] = str(e)[:200]
        except (OSError, ValueError) as e:
            _meteo['erreur'] = str(e)[:200]
        _meteo['le'] = time.time()
        return _meteo['donnees'] or {}


# ── Appareils : dernier passage de chaque appareil, et déconnexion à distance par la direction ──
APPAREIL_OK = re.compile(r'^[A-Za-z0-9_-]{4,64}$')
_appareils_verrou, _appareils_vu = threading.Lock(), {}


def lire_appareils():
    try:
        with open(os.path.join(DATA, 'appareils.json'), encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def ecrire_appareils(d):
    p = os.path.join(DATA, 'appareils.json')
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False)
    os.chmod(p + '.tmp', 0o600)
    os.replace(p + '.tmp', p)


def appareil_revoque(app):
    a = lire_appareils().get(app)
    return bool(a and a.get('revoque'))


def noter_appareil(app, c, nom):
    """Dernier passage (écrit au plus une fois par minute et par appareil)."""
    if time.time() - _appareils_vu.get(app, 0) < 60:
        return
    _appareils_vu[app] = time.time()
    with _appareils_verrou:
        d = lire_appareils()
        a = d.get(app) or {'premier': int(time.time())}
        a.update({'compte': c['id'], 'vu': int(time.time())})
        if nom:
            a['nom'] = nom
        d[app] = a
        ecrire_appareils(d)


def esc_html(x):
    return str(x).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def page_simple(titre, texte, ok=True):
    return ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title><body style="font-family:system-ui,sans-serif;max-width:480px;margin:60px auto;padding:0 20px;color:#1F2A37">'
            '<div style="font-size:44px">%s</div><h2 style="color:#0C508C">%s</h2><p style="line-height:1.5">%s</p></body>'
            % (titre, '✅' if ok else '⚠️', titre, texte)).encode('utf-8')


class Gestion(BaseHTTPRequestHandler):
    server_version = 'SublimeSynchro/' + VERSION
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        print('%s %s' % (getattr(self, 'qui', '-'), (fmt % args).split('?')[0]), flush=True)

    def ip(self):
        return self.headers.get('X-Forwarded-For', self.client_address[0]).split(',')[0].strip()

    def repondre(self, code, corps=b'', type_='application/json', autres=None):
        if isinstance(corps, (dict, list)):
            corps = json.dumps(corps, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, PUT, POST, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'X-Code, X-Appareil, X-Appareil-Nom, Content-Type, If-None-Match')
        self.send_header('Access-Control-Expose-Headers', 'ETag')
        self.send_header('Access-Control-Max-Age', '86400')
        if corps:
            self.send_header('Content-Type', type_)
        self.send_header('Content-Length', str(len(corps)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (autres or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if corps and self.command != 'HEAD':
            self.wfile.write(corps)

    def compte(self):
        ip = self.ip()
        if bloque(ip):
            self.repondre(429, {'erreur': 'Trop d’essais : réessayez dans quelques minutes'})
            return None
        if not comptes():
            self.repondre(503, {'erreur': 'Aucun compte sur le serveur : lancez « sudo sublime-comptes ajouter »'})
            return None
        c = compte_du_code(self.headers.get('X-Code', ''))
        if not c:
            noter_echec(ip)
            time.sleep(0.6)
            self.repondre(401, {'erreur': 'Code incorrect'})
            return None
        self.qui = c['id']
        app = self.headers.get('X-Appareil', '')
        if APPAREIL_OK.match(app):
            if appareil_revoque(app):
                self.repondre(401, {'erreur': 'Cet appareil a été déconnecté par la direction', 'revoque': True})
                return None
            nom = re.sub(r'[^A-Za-z0-9 ._()-]', '', self.headers.get('X-Appareil-Nom', ''))[:40]
            noter_appareil(app, c, nom)
        if c.get('role') == 'relais' and not RELAIS_OK.match(self.path.split('?')[0]):
            self.repondre(403, {'erreur': 'Compte réservé au relais SMS'})
            return None
        return c

    def lire_corps(self, maxi):
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > maxi:
            self.rfile.read(min(max(n, 0), maxi))
            self.repondre(413 if n > maxi else 400, {'erreur': 'Taille invalide'})
            return None
        return self.rfile.read(n)

    def decouper(self):
        chemin, _, requete = self.path.partition('?')
        parts = [p for p in chemin.split('/') if p]
        params = dict(p.split('=', 1) for p in requete.split('&') if '=' in p)
        return parts, params

    def do_OPTIONS(self):
        self.repondre(204)

    def do_GET(self):
        parts, params = self.decouper()
        if not parts:
            return self.repondre(200, {'service': 'sublime-synchro', 'version': VERSION, 'ok': True})
        if len(parts) == 3 and parts[:2] == ['pf', 'agenda'] and parts[2].endswith('.ics'):
            # Abonnement d'agenda : pas d'en-tête possible, le jeton secret de l'adresse sert de clé
            ip = self.ip()
            if bloque(ip):
                return self.repondre(429, {'erreur': 'Trop d’essais'})
            ident, _, j = parts[2][:-4].rpartition('-')
            c = next((x for x in comptes() if x['id'] == ident), None)
            if not c or not hmac.compare_digest(j, jeton(ident)):
                noter_echec(ip)
                return self.repondre(404, {'erreur': 'Agenda inconnu'})
            self.qui = ident + ' (agenda)'
            equipe = params.get('equipe') == '1' and c.get('role') == 'direction'
            return self.repondre(200, agenda_ics(c, equipe), 'text/calendar; charset=utf-8')
        if parts == ['pf', 'google', 'retour']:
            return self.retour_google(params)
        c = self.compte()
        if not c:
            return
        if parts == ['pf', 'google']:
            d = lire_g()
            cfg, compte = d.get('config') or {}, (d.get('comptes') or {}).get(c['id']) or {}
            return self.repondre(200, {'configure': bool(cfg.get('clientId')), 'retour': cfg.get('retour', ''),
                                       'clientId': cfg.get('clientId', '') if c.get('role') == 'direction' else '',
                                       'connecte': bool(compte.get('refresh')), 'depuis': compte.get('depuis', 0),
                                       'synchro': compte.get('synchro', 0), 'n': compte.get('n', 0), 'erreur': compte.get('erreur', ''),
                                       'equipe': [k for k, v in (d.get('comptes') or {}).items() if v.get('refresh')] if c.get('role') == 'direction' else []})
        if parts == ['pf', 'google', 'connecter']:
            cfg = lire_g().get('config') or {}
            if not cfg.get('clientId'):
                return self.repondre(409, {'erreur': 'Google Agenda n’est pas encore configuré par la direction'})
            st = '%s.%d' % (c['id'], int(time.time()) + 900)
            q = urllib.parse.urlencode({'client_id': cfg['clientId'], 'redirect_uri': cfg['retour'], 'response_type': 'code',
                                        'scope': G_SCOPE, 'access_type': 'offline', 'prompt': 'consent',
                                        'state': st + '.' + etat_g(st)})
            return self.repondre(200, {'url': G_AUTH + '?' + q})
        if parts == ['moi']:
            return self.repondre(200, {'id': c['id'], 'nom': c.get('nom', c['id']), 'role': c.get('role', 'commercial'),
                                       'email': c.get('email', ''), 'tel': c.get('tel', '')})
        if parts == ['equipe']:
            return self.repondre(200, {'equipe': [{k: x.get(k, '') for k in ('id', 'nom', 'role', 'email', 'tel')} for x in comptes() if x.get('role') != 'relais']})
        if parts == ['pf', 'meteo']:
            return self.repondre(200, {'jours': meteo_secteur(), 'source': 'MET Norway (CC BY 4.0)', 'lieu': 'Saint-Martin-sur-le-Pré'})
        if parts == ['pf', 'appareils']:
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            return self.repondre(200, {'appareils': [dict(v, id=k) for k, v in lire_appareils().items()]})
        if parts == ['sauvegarde']:
            # Archive complète et à jour des données (pour la copie automatique sur le Mac) : direction ou administrateur
            if c.get('role') != 'direction' and not c.get('admin'):
                return self.repondre(403, {'erreur': 'Réservé à la direction et à l’administrateur'})
            with tempfile.TemporaryFile() as tmp:
                with tarfile.open(fileobj=tmp, mode='w:gz') as tar:
                    tar.add(DATA, arcname='sublime-synchro', filter=lambda i: None if i.name.endswith('.tmp') else i)
                n = tmp.tell()
                tmp.seek(0)
                self.send_response(200)
                for k, v in (('Content-Type', 'application/gzip'), ('Content-Length', str(n)), ('Cache-Control', 'no-store'),
                             ('Content-Disposition', 'attachment; filename="sublime-%s.tar.gz"' % time.strftime('%Y-%m-%d_%H%M'))):
                    self.send_header(k, v)
                self.end_headers()
                while True:
                    bloc = tmp.read(1 << 20)
                    if not bloc:
                        break
                    self.wfile.write(bloc)
            return
        if parts == ['pf', 'agendas-perso']:
            return self.repondre(200, {'agendas': mes_agendas(c), 'repetitions': bool(rrulestr)})
        if parts == ['pf', 'agendas-perso', 'evenements']:
            try:
                d = datetime.strptime(params.get('debut', ''), '%Y-%m-%d').replace(tzinfo=PARIS)
                f = datetime.strptime(params.get('fin', ''), '%Y-%m-%d').replace(tzinfo=PARIS) + timedelta(days=1)
                assert timedelta(0) < f - d <= timedelta(days=93)
            except (ValueError, AssertionError):
                return self.repondre(400, {'erreur': 'Période invalide'})
            evts, erreurs = evenements_perso(c, d, f, params.get('forcer') == '1')
            return self.repondre(200, {'evenements': evts, 'erreurs': erreurs})
        if parts == ['pf', 'rh']:
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            with _verrou_rh:
                return self.repondre(200, lire_rh())
        if parts == ['pf', 'coffre']:
            if params.get('resume') == '1':
                if c.get('role') != 'direction':
                    return self.repondre(403, {'erreur': 'Réservé à la direction'})
                res = {}
                for x in [y for y in comptes() if y.get('role') != 'relais']:
                    idx = index_coffre(os.path.join(COFFRE, x['id']))
                    res[x['id']] = {'n': len(idx), 'nonLus': sum(1 for d in idx if not d.get('luLe')),
                                    'dernier': max((d.get('deposeLe', '') for d in idx), default='')}
                return self.repondre(200, res)
            pid = params.get('pour') or c['id']
            if pid != c['id'] and c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Ce coffre ne vous appartient pas'})
            d = dossier_coffre(pid)
            if not d:
                return self.repondre(404, {'erreur': 'Personne inconnue'})
            with _verrou_coffre:
                idx = index_coffre(d)
            return self.repondre(200, {'documents': sorted(idx, key=lambda x: (x.get('periode', ''), x.get('deposeLe', '')), reverse=True)})
        if len(parts) == 4 and parts[:2] == ['pf', 'coffre'] and ID_OK.match(parts[3]):
            pid = parts[2]
            if pid != c['id'] and c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Ce coffre ne vous appartient pas'})
            d = dossier_coffre(pid)
            if not d:
                return self.repondre(404, {'erreur': 'Personne inconnue'})
            with _verrou_coffre:
                idx = index_coffre(d)
                doc = next((x for x in idx if x['id'] == parts[3]), None)
                if not doc:
                    return self.repondre(404, {'erreur': 'Document introuvable'})
                if pid == c['id'] and not doc.get('luLe'):
                    doc['luLe'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
                    ecrire_index(d, idx)
            try:
                with open(os.path.join(d, doc['fichier']), 'rb') as f:
                    contenu = f.read()
            except OSError:
                return self.repondre(404, {'erreur': 'Fichier manquant'})
            return self.repondre(200, contenu, doc.get('mime', 'application/octet-stream'))
        if parts == ['pf', 'rh', 'moi']:
            # Chaque salarié : ses propres entretiens, finalisés seulement (jamais les brouillons ni ceux des autres)
            with _verrou_rh:
                d = lire_rh()
            nom = str(c.get('nom') or '').strip().lower()
            # Saisi en « Autre personne » avant la création du compte : rattaché par le nom (sans identifiant seulement)
            a_moi = lambda e: e.get('salarieId') == c.get('id') or (not e.get('salarieId') and nom and str(e.get('salarieNom') or '').strip().lower() == nom)
            mes = [e for e in d['entretiens'] if a_moi(e) and not e.get('supprime') and e.get('statut') == 'finalise']
            return self.repondre(200, {'entretiens': sorted(mes, key=lambda e: str(e.get('date')), reverse=True)})
        if parts == ['pf', 'leads']:
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            cfg = lire_json(LEADS_CFG, {})
            base = lire_json(LEADS_F, {'leads': [], 'etat': {}})
            limite = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            return self.repondre(200, {'config': {'adresse': cfg.get('adresse', ''), 'dossier': cfg.get('dossier', 'Leads'),
                                                  'actif': bool(cfg.get('actif')), 'mdp': bool(cfg.get('mdp'))},
                                       'etat': base.get('etat', {}), 'leads': [l for l in base['leads'] if l.get('recu', '') >= limite]})
        if parts == ['pf', 'agenda', 'lien']:
            return self.repondre(200, {'chemin': '/pf/agenda/%s-%s.ics' % (c['id'], jeton(c['id'])), 'direction': c.get('role') == 'direction'})
        if parts[:3] == ['pf', 'sms', 'md']:
            # Relais Android (MacroDroid) : réponses en texte brut, « RIEN » s'il n'y a rien à envoyer.
            # cle → clé du prochain SMS ; tel/<cle> et texte/<cle> → numéro et message de ce SMS (s'il est toujours à envoyer)
            f = file_sms(pour_sms(c))
            txt = 'text/plain; charset=utf-8'
            if parts[3:] == ['cle']:
                return self.repondre(200, (f[0]['k'] if f else 'RIEN').encode('utf-8'), txt)
            if len(parts) == 5 and parts[3] in ('tel', 'texte') and ID_OK.match(parts[4]):
                x = next((i for i in f if i['k'] == parts[4]), None)
                return self.repondre(200, (x[parts[3]] if x else 'RIEN').encode('utf-8'), txt)
            return self.repondre(404, b'RIEN', txt)
        if parts == ['pf', 'sms', 'suivant']:
            f = file_sms(pour_sms(c))
            return self.repondre(200, f[0] if f else {'rien': True})
        if parts == ['pf', 'sms', 'file']:
            return self.repondre(200, {'sms': file_sms(pour_sms(c)), 'heuresOk': heures_ok(datetime.now(timezone.utc))})
        if parts == ['pf', 'sms', 'envoyes']:
            return self.repondre(200, {'envoyes': lire_registre()})
        if not parts or parts[0] not in ESPACES:
            return self.repondre(404, {'erreur': 'Inconnu'})
        esp, base = parts[0], os.path.join(DATA, parts[0])
        etats, photos = os.path.join(base, 'etats'), os.path.join(base, 'photos')
        if parts[1:] == ['sante']:
            return self.repondre(200, {'ok': True, 'appareils': len(os.listdir(etats))})
        if parts[1:] == ['etats']:
            sauf = params.get('sauf', '')
            fichiers = sorted(f for f in os.listdir(etats) if f.endswith('.json') and f[:-5] != sauf)
            empreinte = hashlib.sha1(('%d|' % (time.time() // 900)).encode() + '|'.join(
                '%s:%d:%d' % (f, os.path.getmtime(os.path.join(etats, f)) * 1000, os.path.getsize(os.path.join(etats, f)))
                for f in fichiers).encode() + ('|%s|%s' % (c['id'], c.get('role'))).encode()).hexdigest()
            etag = '"%s"' % empreinte
            if self.headers.get('If-None-Match') == etag:
                return self.repondre(304, autres={'ETag': etag})
            if esp == 'pf' and c.get('role') != 'direction':
                etats = lire_etats_pf()
                u = union_pf(etats)
                vis = perimetre(c, u)
                return self.repondre(200, {
                    'appareils': [{'id': a, 'etat': etat_pour(c, e, vis)} for a, e, _ in etats if a != sauf and e.get('app') == ESPACES['pf']],
                    # Ce que l'appareil ne doit plus garder (fiche passée à un collègue, données d'avant ce filtrage…)
                    'perimetre': {'retirer': {col: [[r['id'], r.get('maj') or 0] for k, r in u[col].items() if k not in vis[col]] for col in COLS_PF},
                                  'masques': MASQUES.get(c.get('role'), {}), 'journalDe': c.get('nom') or c['id']}},
                    autres={'ETag': etag})
            appareils = []
            for f in fichiers:
                try:
                    with open(os.path.join(etats, f), encoding='utf-8') as fh:
                        e = json.load(fh)
                    appareils.append({'id': f[:-5], 'etat': sans_sms_passes(e) if esp == 'carte' else e})
                except (OSError, ValueError):
                    pass
            return self.repondre(200, {'appareils': appareils}, autres={'ETag': etag})
        if parts[1:] == ['photos']:
            presentes = {f.rsplit('.', 1)[0] for f in os.listdir(photos) if not f.endswith('.tmp')}
            if esp == 'pf' and c.get('role') != 'direction':
                u = union_pf(lire_etats_pf())
                vis = perimetre(c, u)
                miennes = set(re.findall(r'idb:(ph[A-Za-z0-9]+)', json.dumps([u[col][k] for col in COLS_PF for k in vis[col]])))
                presentes &= miennes
            return self.repondre(200, {'photos': sorted(presentes)})
        if len(parts) == 3 and parts[1] == 'photo' and ID_OK.match(parts[2]):
            for ext, typ in TYPES.values():
                f = os.path.join(photos, parts[2] + '.' + ext)
                if os.path.exists(f):
                    with open(f, 'rb') as fh:
                        return self.repondre(200, fh.read(), typ, {'Cache-Control': 'private, max-age=31536000, immutable'})
            return self.repondre(404, {'erreur': 'Photo absente'})
        self.repondre(404, {'erreur': 'Inconnu'})

    def retour_google(self, params):
        q = {k: urllib.parse.unquote_plus(v) for k, v in params.items()}
        html = 'text/html; charset=utf-8'
        st, _, sig = q.get('state', '').rpartition('.')
        ident, _, exp = st.partition('.')
        if not st or not hmac.compare_digest(sig, etat_g(st)) or not exp.isdigit() or int(exp) < time.time():
            return self.repondre(400, page_simple('Lien expiré', 'Recommencez depuis l’appli : Agenda → 📅 Agendas → Connecter Google Agenda.', False), html)
        if q.get('error'):
            return self.repondre(200, page_simple('Connexion annulée', 'Google Agenda n’a pas été connecté. Vous pouvez fermer cette page.', False), html)
        d = lire_g()
        cfg = d.get('config') or {}
        code, r = g_requete('POST', G_TOKEN, {'client_id': cfg.get('clientId', ''), 'client_secret': cfg.get('secret', ''), 'code': q.get('code', ''),
                                              'redirect_uri': cfg.get('retour', ''), 'grant_type': 'authorization_code'}, form=True)
        if code != 200 or not r.get('refresh_token'):
            return self.repondre(200, page_simple('Échec de la connexion', 'Google a refusé (%s). Réessayez depuis l’appli.' % esc_html(r.get('error_description') or r.get('error') or code), False), html)
        with _verrou_g:
            d = lire_g()
            ancien = (d.get('comptes') or {}).get(ident) or {}
            d.setdefault('comptes', {})[ident] = {'refresh': r['refresh_token'], 'depuis': time.time(), 'agenda': ancien.get('agenda'), 'faits': ancien.get('faits', {})}
            ecrire_g(d)
            _jetons_g[ident] = (r.get('access_token', ''), time.time() + int(r.get('expires_in', 3600)))
        self.qui = ident + ' (Google)'
        n = synchro_google(ident)
        err = ((lire_g().get('comptes') or {}).get(ident) or {}).get('erreur')
        if err:
            return self.repondre(200, page_simple('Connecté, mais…', esc_html(err), False), html)
        return self.repondre(200, page_simple('Google Agenda connecté', 'Un agenda « Sublime Toit » a été créé dans votre Google Agenda, avec vos rendez-vous (%d). '
                                                                         'Il se met à jour tout seul. Vous pouvez fermer cette page et revenir à l’appli.' % n), html)

    def do_POST(self):
        self.do_PUT()

    def do_PUT(self):
        c = self.compte()
        if not c:
            return
        parts, _ = self.decouper()
        if len(parts) == 4 and parts[:3] == ['pf', 'sms', 'envoye'] and ID_OK.match(parts[3]):
            n = int(self.headers.get('Content-Length') or 0)
            if 0 < n < 100000:
                self.rfile.read(n)
            noter_envoye(parts[3], c['id'])
            return self.repondre(200, {'ok': True})
        if len(parts) == 3 and parts[:2] == ['pf', 'coffre']:
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Seule la direction dépose des documents'})
            d = dossier_coffre(parts[2])
            if not d:
                return self.repondre(404, {'erreur': 'Personne inconnue'})
            corps = self.lire_corps(MAX_DOC)
            if corps is None:
                return
            mime, ext = type_fichier(corps)
            if not mime:
                return self.repondre(415, {'erreur': 'Format refusé : PDF, JPEG ou PNG uniquement'})
            q = {k: urllib.parse.unquote_plus(v) for k, v in self.decouper()[1].items()}
            typ = q.get('type') if q.get('type') in TYPES_DOC else 'autre'
            periode = q.get('periode', '') if re.match(r'^\d{4}-\d{2}$', q.get('periode', '')) else ''
            nom = re.sub(r'[\x00-\x1f/\\]', '', q.get('nom', ''))[:120] or 'Document.' + ext
            did = hashlib.sha1(corps).hexdigest()[:20]
            with _verrou_coffre:
                idx = index_coffre(d)
                if any(x['id'] == did for x in idx):
                    return self.repondre(409, {'erreur': 'Ce document est déjà dans le coffre'})
                fichier = did + '.' + ext
                ecrire(os.path.join(d, fichier), corps)
                os.chmod(os.path.join(d, fichier), 0o600)
                doc = {'id': did, 'fichier': fichier, 'nom': nom, 'type': typ, 'periode': periode, 'mime': mime, 'taille': len(corps),
                       'deposeLe': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'), 'par': c['id']}
                idx.append(doc)
                ecrire_index(d, idx)
            return self.repondre(200, doc)
        if parts[:2] == ['pf', 'appareils'] and len(parts) == 4 and parts[3] in ('deconnecter', 'retablir') and APPAREIL_OK.match(parts[2]):
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            n = int(self.headers.get('Content-Length') or 0)
            if 0 < n < 10000:
                self.rfile.read(n)
            with _appareils_verrou:
                d = lire_appareils()
                if parts[2] not in d:
                    return self.repondre(404, {'erreur': 'Appareil inconnu'})
                if parts[3] == 'deconnecter':
                    d[parts[2]].update({'revoque': int(time.time()), 'revoquePar': c['id']})
                else:
                    d[parts[2]].pop('revoque', None)
                ecrire_appareils(d)
            return self.repondre(200, {'ok': True})
        if parts == ['pf', 'doublon']:
            corps = self.lire_corps(5000)
            if corps is None:
                return
            try:
                q = json.loads(corps)
                assert isinstance(q, dict)
            except (ValueError, AssertionError):
                return self.repondre(400, {'erreur': 'Requête illisible'})
            return self.repondre(200, chercher_doublon(q))
        if parts[:2] == ['pf', 'leads'] and len(parts) == 3 and parts[2] in ('config', 'verifier'):
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            corps = self.lire_corps(20000)
            if corps is None:
                return
            if parts[2] == 'config':
                try:
                    d = json.loads(corps or b'{}')
                    assert isinstance(d, dict)
                except (ValueError, AssertionError):
                    return self.repondre(400, {'erreur': 'Réglages illisibles'})
                ancien = lire_json(LEADS_CFG, {})
                adr = str(d.get('adresse', '')).strip()[:200]
                if adr and not re.match(r'^[^@\s]+@[^@\s]+\.[a-z]{2,}$', adr, re.I):
                    return self.repondre(400, {'erreur': 'Adresse e-mail invalide'})
                mdp = re.sub(r'\s+', '', str(d.get('mdp') or '')) or (ancien.get('mdp', '') if adr == ancien.get('adresse') else '')
                nouv = {'adresse': adr, 'mdp': mdp, 'dossier': str(d.get('dossier') or 'Leads').strip()[:100] or 'Leads',
                        'actif': bool(d.get('actif', True)) and bool(adr)}
                ecrire(LEADS_CFG, json.dumps(nouv).encode('utf-8'))
                os.chmod(LEADS_CFG, 0o600)
                if adr != ancien.get('adresse') or nouv['dossier'] != ancien.get('dossier'):
                    with _verrou_leads:
                        base = lire_json(LEADS_F, {'leads': [], 'etat': {}})
                        base.pop('uidvalidity', None)
                        base.pop('dernier_uid', None)
                        base['etat'] = {}
                        ecrire(LEADS_F, json.dumps(base, ensure_ascii=False).encode('utf-8'))
            etat = relever_leads()
            return self.repondre(200, {'ok': not etat.get('erreur'), 'etat': etat})
        if parts == ['pf', 'rh']:
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            corps = self.lire_corps(MAX_RH)
            if corps is None:
                return
            try:
                recu = json.loads(corps or b'{}')
                assert isinstance(recu, dict)
            except (ValueError, AssertionError):
                return self.repondre(400, {'erreur': 'Données RH illisibles'})
            with _verrou_rh:
                d = fusion_rh(lire_rh(), recu)
                ecrire(RH, json.dumps(d, ensure_ascii=False).encode('utf-8'))
                os.chmod(RH, 0o600)
            return self.repondre(200, d)
        if parts[:2] == ['pf', 'google']:
            corps = b''
            n = int(self.headers.get('Content-Length') or 0)
            if n:
                corps = self.lire_corps(20000)
                if corps is None:
                    return
            if parts == ['pf', 'google', 'config']:
                if c.get('role') != 'direction' and not c.get('admin'):
                    return self.repondre(403, {'erreur': 'Réservé à la direction'})
                try:
                    x = json.loads(corps or b'{}')
                    cid, sec, ret = str(x.get('clientId', '')).strip(), str(x.get('secret', '')).strip(), str(x.get('retour', '')).strip()
                    assert re.match(r'^[\w.-]+\.apps\.googleusercontent\.com$', cid) and 10 <= len(sec) <= 200
                    assert re.match(r'^https://[^\s/]+\.[^\s/]+/pf/google/retour$', ret) or (G_API and ret.startswith('http://127.0.0.1:'))
                except (ValueError, AssertionError, AttributeError):
                    return self.repondre(400, {'erreur': 'Identifiant client, code secret ou adresse de retour invalide'})
                with _verrou_g:
                    d = lire_g()
                    d['config'] = {'clientId': cid, 'secret': sec, 'retour': ret}
                    ecrire_g(d)
                return self.repondre(200, {'ok': True})
            if parts == ['pf', 'google', 'deconnecter']:
                with _verrou_g:
                    d = lire_g()
                    compte = (d.get('comptes') or {}).pop(c['id'], None)
                    ecrire_g(d)
                    _jetons_g.pop(c['id'], None)
                if compte and compte.get('refresh'):
                    g_requete('POST', G_REVOKE, {'token': compte['refresh']}, form=True)
                return self.repondre(200, {'ok': True})
            if parts == ['pf', 'google', 'synchroniser']:
                n = synchro_google(c['id'])
                compte = (lire_g().get('comptes') or {}).get(c['id']) or {}
                return self.repondre(200 if not compte.get('erreur') else 502, {'ok': not compte.get('erreur'), 'n': n, 'erreur': compte.get('erreur', '')})
            return self.repondre(404, {'erreur': 'Inconnu'})
        if parts == ['pf', 'agendas-perso']:
            corps = self.lire_corps(200000)
            if corps is None:
                return
            try:
                liste = json.loads(corps).get('agendas')
                assert isinstance(liste, list) and len(liste) <= 12
            except (ValueError, AssertionError, AttributeError):
                return self.repondre(400, {'erreur': 'Données illisibles'})
            avant = {a['id']: a for a in lire_perso().get(c['id'], [])}
            propres = []
            for a in liste:
                u = url_agenda(a.get('url'))
                if not u:
                    return self.repondre(400, {'erreur': 'Lien d’agenda invalide : « %s »' % str(a.get('url', ''))[:60]})
                ident = a.get('id') if isinstance(a.get('id'), str) and a.get('id') in avant else c['id'] + '-' + hashlib.sha1(os.urandom(8)).hexdigest()[:10]
                propres.append({'id': ident, 'nom': str(a.get('nom') or 'Agenda perso')[:60], 'url': u,
                                'voir': 'details' if a.get('voir') == 'details' else 'occupe'})
            with _verrou_perso:
                tout = lire_perso()
                tout[c['id']] = propres
                ecrire(PERSO, json.dumps(tout, ensure_ascii=False, indent=1).encode('utf-8'))
                for ident in set(avant) - {a['id'] for a in propres}:      # agenda retiré : sa copie aussi
                    try:
                        os.remove(os.path.join(PERSO_CACHE, ident + '.ics'))
                    except OSError:
                        pass
                    _etat_perso.pop(ident, None)
                for a in propres:                                          # nouveau ou lien changé : on le lit tout de suite
                    if a['id'] not in avant or avant[a['id']]['url'] != a['url']:
                        charger_agenda(a, True)
            return self.repondre(200, {'ok': True, 'agendas': mes_agendas(c)})
        if len(parts) != 3 or parts[0] not in ESPACES or not ID_OK.match(parts[2]):
            return self.repondre(404, {'erreur': 'Inconnu'})
        esp, base = parts[0], os.path.join(DATA, parts[0])
        if parts[1] == 'etat':
            corps = self.lire_corps(MAX_ETAT)
            if corps is None:
                return
            try:
                etat = json.loads(corps)
                assert etat.get('app') == ESPACES[esp]
                if esp == 'carte':
                    assert isinstance(etat.get('portes'), list)
            except (ValueError, AssertionError, AttributeError):
                return self.repondre(400, {'erreur': 'Données illisibles'})
            if esp == 'pf':
                ancien = next((e for a, e, _ in lire_etats_pf() if a == parts[2]), None)
                if ancien is not None and proprietaire(parts[2], ancien) not in (None, c['id']):
                    return self.repondre(403, {'erreur': 'Cet appareil est enregistré au nom d’un autre compte'})
                if c.get('role') != 'direction':
                    etat = controler_envoi(c, etat, parts[2])
                if c.get('role') != 'direction' or etat.get('par') != c['id']:
                    etat['par'] = c['id']
                    corps = json.dumps(etat, ensure_ascii=False).encode('utf-8')
            ecrire(os.path.join(base, 'etats', parts[2] + '.json'), corps)
            if esp == 'pf':
                _reveil_g.set()                  # Google Agenda : recopie peu après
            return self.repondre(200, {'ok': True})
        if parts[1] == 'photo':
            corps = self.lire_corps(MAX_PHOTO)
            if corps is None:
                return
            t = TYPES.get(corps[:2])
            if not t or (t[0] == 'webp' and corps[8:12] != b'WEBP') or (t[0] == 'pdf' and (esp != 'pf' or corps[:5] != b'%PDF-')):
                return self.repondre(400, {'erreur': 'Image non reconnue'})
            if any(os.path.exists(os.path.join(base, 'photos', parts[2] + '.' + x)) for x, _ in TYPES.values()):
                return self.repondre(200, {'ok': True, 'deja': True})   # une photo déposée n'est jamais remplacée
            ecrire(os.path.join(base, 'photos', parts[2] + '.' + t[0]), corps)
            return self.repondre(200, {'ok': True})
        self.repondre(404, {'erreur': 'Inconnu'})

    def do_DELETE(self):
        c = self.compte()
        if not c:
            return
        parts, params = self.decouper()
        if len(parts) == 4 and parts[:2] == ['pf', 'coffre'] and ID_OK.match(parts[3]):
            if c.get('role') != 'direction':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            d = dossier_coffre(parts[2])
            if not d:
                return self.repondre(404, {'erreur': 'Personne inconnue'})
            with _verrou_coffre:
                idx = index_coffre(d)
                doc = next((x for x in idx if x['id'] == parts[3]), None)
                if not doc:
                    return self.repondre(404, {'erreur': 'Document introuvable'})
                try:
                    os.remove(os.path.join(d, doc['fichier']))
                except OSError:
                    pass
                ecrire_index(d, [x for x in idx if x['id'] != parts[3]])
            return self.repondre(200, {'ok': True})
        if len(parts) == 3 and parts[0] in ESPACES and parts[1:] == ['etats', 'anciens']:
            if c.get('role') != 'direction' and parts[0] == 'pf':
                return self.repondre(403, {'erreur': 'Réservé à la direction'})
            try:
                jours = max(1.0, float(params.get('jours', '30')))
            except ValueError:
                jours = 30.0
            limite, supprimes = time.time() - jours * 86400, []
            dossier = os.path.join(DATA, parts[0], 'etats')
            for f in os.listdir(dossier):
                p = os.path.join(dossier, f)
                if f.endswith('.json') and f != 'relais-sms.json' and os.path.getmtime(p) < limite:
                    os.remove(p)
                    supprimes.append(f[:-5])
            return self.repondre(200, {'ok': True, 'supprimes': supprimes})
        self.repondre(404, {'erreur': 'Inconnu'})


if __name__ == '__main__':
    print('Sublime Toit – synchro %s sur %s:%d, %d compte(s), données dans %s' % (VERSION, HOTE, PORT, len(comptes()), DATA), flush=True)
    threading.Thread(target=boucle_google, daemon=True).start()
    threading.Thread(target=boucle_leads, daemon=True).start()
    ThreadingHTTPServer((HOTE, PORT), Gestion).serve_forever()
