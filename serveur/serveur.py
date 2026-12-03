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
import hashlib, hmac, json, os, re, tarfile, tempfile, threading, time, urllib.request
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = '1.6.0'
DATA = os.environ.get('SUBLIME_DATA', '/var/lib/sublime-synchro')
COMPTES = os.path.join(DATA, 'comptes.json')
HOTE = os.environ.get('SUBLIME_HOTE', '127.0.0.1')
PORT = int(os.environ.get('SUBLIME_PORT', '8787'))
ID_OK = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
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


def file_sms(pour):
    """SMS à envoyer maintenant par cette personne, d'après l'état de plateforme le plus récent."""
    dossier = os.path.join(DATA, 'pf', 'etats')
    fichiers = [os.path.join(dossier, f) for f in os.listdir(dossier) if f.endswith('.json')]
    if not fichiers:
        return []
    try:
        with open(max(fichiers, key=os.path.getmtime), encoding='utf-8') as f:
            items = json.load(f).get('smsAFaire') or []
    except (OSError, ValueError):
        return []
    maintenant, reg, out = datetime.now(timezone.utc), lire_registre(), []
    if not heures_ok(maintenant):
        return []
    for it in items:
        if not isinstance(it, dict) or it.get('pour') != pour or not ID_OK.match(str(it.get('k', ''))) or it['k'] in reg:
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


def agenda_ics(c, equipe):
    dossier = os.path.join(DATA, 'pf', 'etats')
    fichiers = [os.path.join(dossier, f) for f in os.listdir(dossier) if f.endswith('.json')]
    evs = []
    if fichiers:
        try:
            with open(max(fichiers, key=os.path.getmtime), encoding='utf-8') as f:
                evs = json.load(f).get('agendaRdv') or []
        except (OSError, ValueError):
            evs = []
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
        elif nom in ('SUMMARY', 'LOCATION', 'UID', 'RRULE', 'DURATION', 'STATUS', 'TRANSP'):
            bloc[nom] = ics_valeur(val) if nom in ('SUMMARY', 'LOCATION') else val.strip()
    # Occurrences modifiées (RECURRENCE-ID) : remplacent l'occurrence d'origine
    remplace = {(e.get('UID'), e['RECURRENCE-ID'][0].astimezone(timezone.utc)) for e in evts if 'RECURRENCE-ID' in e}
    out = []
    for e in evts:
        if 'DTSTART' not in e or e.get('STATUS', '').upper() == 'CANCELLED' or str(e.get('UID', '')).endswith('@sublime-toit'):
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
                        'titre': e.get('SUMMARY', '') or '(sans titre)', 'lieu': e.get('LOCATION', '')})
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
                             'titre': x['titre'] if details else 'Occupé', 'lieu': x['lieu'] if details else '', 'prive': not details})
    tout.sort(key=lambda x: x['debut'])
    return tout, erreurs


def mes_agendas(c):
    return [{'id': a['id'], 'nom': a.get('nom', ''), 'url': a['url'], 'voir': a.get('voir', 'occupe'),
             'maj': _etat_perso.get(a['id'], {}).get('maj') or (os.path.getmtime(os.path.join(PERSO_CACHE, a['id'] + '.ics'))
                                                                   if os.path.exists(os.path.join(PERSO_CACHE, a['id'] + '.ics')) else 0),
             'erreur': _etat_perso.get(a['id'], {}).get('erreur', '')} for a in lire_perso().get(c['id'], [])]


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
        self.send_header('Access-Control-Allow-Headers', 'X-Code, Content-Type, If-None-Match')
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
        c = self.compte()
        if not c:
            return
        if parts == ['moi']:
            return self.repondre(200, {'id': c['id'], 'nom': c.get('nom', c['id']), 'role': c.get('role', 'commercial'),
                                       'email': c.get('email', ''), 'tel': c.get('tel', '')})
        if parts == ['equipe']:
            return self.repondre(200, {'equipe': [{k: x.get(k, '') for k in ('id', 'nom', 'role', 'email', 'tel')} for x in comptes()]})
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
        if parts == ['pf', 'agenda', 'lien']:
            return self.repondre(200, {'chemin': '/pf/agenda/%s-%s.ics' % (c['id'], jeton(c['id'])), 'direction': c.get('role') == 'direction'})
        if parts == ['pf', 'sms', 'suivant']:
            f = file_sms(c['id'])
            return self.repondre(200, f[0] if f else {'rien': True})
        if parts == ['pf', 'sms', 'file']:
            return self.repondre(200, {'sms': file_sms(c['id']), 'heuresOk': heures_ok(datetime.now(timezone.utc))})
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
                for f in fichiers).encode()).hexdigest()
            etag = '"%s"' % empreinte
            if self.headers.get('If-None-Match') == etag:
                return self.repondre(304, autres={'ETag': etag})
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
            return self.repondre(200, {'photos': sorted({f.rsplit('.', 1)[0] for f in os.listdir(photos) if not f.endswith('.tmp')})})
        if len(parts) == 3 and parts[1] == 'photo' and ID_OK.match(parts[2]):
            for ext, typ in TYPES.values():
                f = os.path.join(photos, parts[2] + '.' + ext)
                if os.path.exists(f):
                    with open(f, 'rb') as fh:
                        return self.repondre(200, fh.read(), typ, {'Cache-Control': 'private, max-age=31536000, immutable'})
            return self.repondre(404, {'erreur': 'Photo absente'})
        self.repondre(404, {'erreur': 'Inconnu'})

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
            ecrire(os.path.join(base, 'etats', parts[2] + '.json'), corps)
            return self.repondre(200, {'ok': True})
        if parts[1] == 'photo':
            corps = self.lire_corps(MAX_PHOTO)
            if corps is None:
                return
            t = TYPES.get(corps[:2])
            if not t or (t[0] == 'webp' and corps[8:12] != b'WEBP') or (t[0] == 'pdf' and (esp != 'pf' or corps[:5] != b'%PDF-')):
                return self.repondre(400, {'erreur': 'Image non reconnue'})
            ecrire(os.path.join(base, 'photos', parts[2] + '.' + t[0]), corps)
            return self.repondre(200, {'ok': True})
        self.repondre(404, {'erreur': 'Inconnu'})

    def do_DELETE(self):
        c = self.compte()
        if not c:
            return
        parts, params = self.decouper()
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
    ThreadingHTTPServer((HOTE, PORT), Gestion).serve_forever()
