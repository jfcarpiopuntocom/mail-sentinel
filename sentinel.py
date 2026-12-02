"""Mail sentinel: watches one IMAP inbox (read-only) and forwards replies written by real people to the owner by e-mail and Slack.
Runs on a GitHub Actions schedule so it works while the owner's laptop is off. Standard library only.

Privacy rules (this repository is PUBLIC):
- No addresses, names, subjects or bodies are ever stored here or printed to the job log. Only counts and timestamps.
- State (estado.json on branch `estado`) holds the last IMAP UID per folder, a heartbeat and SHA-256 hashes of alerted Message-IDs.
- Credentials come from encrypted Actions secrets.
Config (env): IMAP_HOST, IMAP_USER, IMAP_PASS, SMTP_PORT, FORWARD_TO, SLACK_TOKEN, SLACK_CHANNEL, STATE_FILE.
Test: python sentinel.py selftest"""
import datetime, email, email.header, email.message, email.policy, email.utils, hashlib, imaplib, json, os, re, smtplib, sys
import urllib.request

FOLDERS = ('INBOX', 'INBOX.Archive')
NOT_HUMAN = re.compile(r'mailer-daemon|postmaster|undeliver|delivery status|delivery failed|returned mail|failure notice|no se pudo entregar|'
                       r'respuesta autom|automatic reply|auto.?reply|out of office|fuera de (la )?oficina|ausencia|gracias por contactarnos|'
                       r'hemos recibido|report domain|dmarc|noreply|no-reply', re.I)


def is_human_reply(sender, subject, own_domain):
    """A person answering one of our e-mails: subject starts with Re:/Fwd:, not a bounce/auto-ack/report, not ourselves."""
    if NOT_HUMAN.search(sender + ' ' + subject) or sender.endswith('@' + own_domain):
        return False
    return bool(re.match(r'\s*(re|rv|fw|fwd)\s*:', subject, re.I))


def subject_of(m):
    try:
        return str(email.header.make_header(email.header.decode_header(m.get('Subject') or '')))
    except Exception:
        return m.get('Subject') or ''


def body_of(m):
    for p in m.walk():
        if p.get_content_type() == 'text/plain':
            raw = p.get_payload(decode=True) or b''
            return raw.decode(p.get_content_charset() or 'utf-8', 'ignore')
    return ''


def slack(text):
    req = urllib.request.Request('https://slack.com/api/chat.postMessage',
                                 data=json.dumps({'channel': os.environ['SLACK_CHANNEL'], 'text': text}).encode(),
                                 headers={'Authorization': 'Bearer ' + os.environ['SLACK_TOKEN'], 'Content-Type': 'application/json; charset=utf-8'})
    return json.loads(urllib.request.urlopen(req, timeout=30).read()).get('ok')


def forward(subject, text, raw):
    m = email.message.EmailMessage(policy=email.policy.SMTP)
    m['From'], m['To'], m['Subject'] = os.environ['IMAP_USER'], os.environ['FORWARD_TO'], subject
    m.set_content(text)
    m.add_attachment(raw, maintype='message', subtype='rfc822', filename='correo-original.eml')
    with smtplib.SMTP_SSL(os.environ['IMAP_HOST'], int(os.environ.get('SMTP_PORT', '465')), timeout=60) as s:
        s.login(os.environ['IMAP_USER'], os.environ['IMAP_PASS'])
        s.send_message(m)


def run():
    path = os.environ.get('STATE_FILE', 'estado.json')
    st = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else {}
    uid, alerted = dict(st.get('uid', {})), list(st.get('avisados', []))
    own = os.environ['IMAP_USER'].split('@')[1]
    n_new = n_alert = 0
    M = imaplib.IMAP4_SSL(os.environ['IMAP_HOST'], 993, timeout=60)
    M.login(os.environ['IMAP_USER'], os.environ['IMAP_PASS'])
    try:
        for f in FOLDERS:
            M.select(f, readonly=True)  # read-only: never marks anything as read
            last = int(uid.get(f, 0))
            uids = [int(u) for u in M.uid('search', None, 'UID', f'{last + 1}:*')[1][0].split() if int(u) > last]
            if f not in uid:  # first run for this folder: start from now, do not replay history
                uid[f] = max(uids, default=0)
                continue
            for u in uids:
                raw = M.uid('fetch', str(u), '(BODY.PEEK[])')[1][0][1]
                m = email.message_from_bytes(raw)
                sender = email.utils.parseaddr(m.get('From') or '')[1].lower()
                subj = subject_of(m)
                key = hashlib.sha256((m.get('Message-ID') or '').strip().encode() or raw).hexdigest()
                n_new += 1
                if is_human_reply(sender, subj, own) and key not in alerted:
                    body = ' '.join(body_of(m).split())
                    sent = []
                    try:  # independent channels: one delivered is enough
                        sent.append(bool(slack(f'📬 *Respuesta de un prospecto en {os.environ["IMAP_USER"]}* (aviso desde la nube)\n'
                                     f'• *{m.get("From")}* · {subj}\n  {body[:300]}')))
                    except Exception as e:
                        print('slack-fallo', type(e).__name__)
                    try:
                        forward(f'Respuesta de prospecto: {subj}', f'De: {m.get("From")}\nAsunto: {subj}\n\n{body_of(m)[:3000]}\n\n'
                            '(Aviso desde la nube. El correo original va adjunto: abrelo y responde desde ahi.)', raw)
                        sent.append(True)
                    except Exception as e:
                        print('correo-fallo', type(e).__name__)
                    if not any(sent):
                        raise RuntimeError('both channels failed')  # UID not advanced: retried next run
                    alerted.append(key)
                    json.dump({**st, 'uid': uid, 'avisados': alerted[-500:]}, open(path, 'w', encoding='utf-8'))  # survives a killed run
                    n_alert += 1
                uid[f] = u  # advance only after this message was fully handled
    finally:
        try:
            M.logout()
        except Exception:
            pass
        json.dump({'uid': uid, 'avisados': alerted[-500:], 'ok': True,
                   'ultima_vuelta': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}, open(path, 'w', encoding='utf-8'))
    print(f'ok nuevos={n_new} avisos={n_alert}')


def selftest():
    assert is_human_reply('ana@cliente.com', 'Re: una consulta', 'avatiun.com')
    assert is_human_reply('ana@cliente.com', 'RE: lo que el reporte del lunes no dice', 'avatiun.com')
    assert not is_human_reply('mailer-daemon@x.com', 'Undeliverable: Re: hola', 'avatiun.com')
    assert not is_human_reply('info@otc.cl', '¡Gracias por contactarnos! Re: una alianza', 'avatiun.com')
    assert not is_human_reply('ana@cliente.com', 'Respuesta automática: Re: una consulta', 'avatiun.com')
    assert not is_human_reply('jfcarpio@avatiun.com', 'Re: algo', 'avatiun.com')
    assert not is_human_reply('ana@cliente.com', 'Hola', 'avatiun.com')
    print('selftest OK')


if __name__ == '__main__':
    if sys.argv[1:2] == ['selftest']:
        selftest()
    else:
        try:
            run()
        except Exception as e:  # never print message data: only the error type
            path = os.environ.get('STATE_FILE', 'estado.json')
            st = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else {}
            st.update(ok=False, error=type(e).__name__,
                      ultima_vuelta=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
            json.dump(st, open(path, 'w', encoding='utf-8'))
            print('error', type(e).__name__)
            sys.exit(1)
