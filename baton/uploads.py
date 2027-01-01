"""The upload cards in a chat: one picture each, put on S3 only when you press its button.

A card is a saved message of kind "upload". The chat model asks for one with a baton-upload block, or a task itself literally asks for
it (s3.find). Neither can press a button: only the page's own request gets to act().

  ready      waits for your click          uploading  aws runs, or is about to
  exists     another file is there already verifying  it was sent, and the public address is being compared
  failed     with the real error           live       the public address showed exactly these bytes. Nothing else makes it live
  declined   you didn't want it

"stored" is baton's own copy in the chat's folder: what you saw, what is sent and what is compared. "sent" is whether the picture may have
reached S3, so that it can be checked again. A job refers to a card as "<message id>/upload".

With Keep going off, a job that needs a picture is a held message with "uploads", its refs, and "waits" while it starts by itself once
they're live. "itself" says that it did.

An upload is followed by a thread of its own, without the chats' lock. What it needs is saved before aws starts, so after a restart
another thread carries on, and nothing is ever sent twice.
"""
import hashlib
import json
import re
import secrets
import threading
import time
import traceback

from . import chats, config, onward, pictures, runs, s3

BLOCK = re.compile(r"^[ \t]*```[ \t]*baton-upload[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?", re.M | re.S)
OPEN, MOVING = ("ready", "exists", "failed"), ("uploading", "verifying")
FROM = {"upload": ("ready", "failed", "declined"), "replace": ("exists",), "check": ("failed",), "decline": OPEN}
HIDDEN = ("path", "stored", "sha256", "terminal")  # the page never gets these
LOOK = 0.5      # seconds between looks at a running upload
PATIENCE = 60   # seconds a terminal that's there may be unreadable before it counts as gone
LOST = "Baton lost sight of this upload, so it isn't known whether the picture arrived. Check again to find out."
COPY_GONE = "Baton's own copy of the picture is gone, so the public address can't be compared with it."
WAITS = {"ready": "waits for you to upload {}", "exists": "waits for you to say whether {} replaces the file that's there",
         "failed": "waits for you, because uploading {} didn't work", "uploading": "waits until {} is live", "verifying": "waits until {} is live"}
# For the chat model. What aws said isn't in here
TOLD = {"ready": "waiting for the person to press Upload", "uploading": "being sent", "verifying": "sent, and being checked",
        "exists": "waiting for the person, because another file is at that address", "live": "live, confirmed by Baton",
        "failed": "it didn't work, and the person can try again", "declined": "the person chose not to upload it"}


def wanted(text):
    """(the answer without its uploads, [{"id", "file", "to"}], [what's wrong with the others])."""
    text, found, wrong = onward.blocks(BLOCK, text)
    good = []
    for ask in found:
        if set(ask) != {"id", "file", "to"} or not all(isinstance(v, str) and v.strip() for v in ask.values()):
            wrong.append("an upload needs exactly an id, one file and where it goes to")
        else:
            good.append({k: v.strip() for k, v in ask.items()})
    return text, good, wrong


def cards(chat):
    return [m for m in chat["messages"] if m["kind"] == "upload"]


def ref(m):
    return f"{m['id']}/upload"


def of(chat, refs):
    return [m for m in cards(chat) if ref(m) in refs]


def opened(chat):
    """The cards that wait for you."""
    return [m for m in cards(chat) if m["state"] in OPEN]


def moving(chat):
    return [m for m in cards(chat) if m["state"] in MOVING]


def named(some):
    return onward.listed([onward.quote(name) for name in dict.fromkeys(m["name"] for m in some)])


def stands(chat, refs):
    """What a job that needs these waits for, as onward's needs() says it: (kind, in words), or (None, "")."""
    mine = of(chat, refs)
    for states, kind in ((("declined",), "left"), *(((s,), "you") for s in OPEN), (MOVING, "after")):
        some = [m for m in mine if m["state"] in states]
        if some:
            return kind, f"skipped: you chose not to upload {named(some)}" if kind == "left" else WAITS[some[0]["state"]].format(named(some))
    return None, ""


def until(chat, refs):
    """For a held job."""
    some = [m for m in of(chat, refs) if m["state"] != "live"]
    return f"Starts by itself once {named(some)} {'is' if len(some) == 1 else 'are'} live."


def told(m):
    """A card for the chat model: how it stands, its file's name and its addresses."""
    return f"Upload {m['upload']}: {m['name']} to {m['to']}, public address {m['public']} [{TOLD[m['state']]}]"


def confirmed(chat, refs):
    """What is added to the task of a job that waited. Its words can't look like a request to send something, or baton would refuse it."""
    done = [m for m in of(chat, refs) if m["state"] == "live"]
    if not done:
        return ""
    one = len(done) == 1
    rows = "\n".join(f"- {m['public']} ({m['type']}, {m['width']} x {m['height']} pixels)" for m in done)
    return (f"\n\n{'This picture is' if one else 'These pictures are'} live at {'its' if one else 'their'} public address:\n{rows}\n"
            f"Baton confirmed that, so don't check or fetch {'it' if one else 'them'}. Any step about putting {'it' if one else 'them'} online is finished.")


def mentioned(chat, task):
    """{destination: its card} for the S3 or public addresses in this task. The latest counts, but a declined one only when there's no other."""
    found = {}
    for m in cards(chat):
        if any(re.search(re.escape(address) + r"(?![\w-])", task) for address in (m["to"], m["public"])):
            if m["to"] not in found or m["state"] != "declined" or found[m["to"]]["state"] == "declined":
                found[m["to"]] = m
    return found


def mark(m):
    """What the page sends back with a click, so that it's only for the card as it was shown. Each try has its own."""
    return hashlib.sha256(json.dumps([m[k] for k in ("sha256", "to", "public", "state", "sent", "terminal")]).encode()).hexdigest()


def shown(m):
    return dict({k: v for k, v in m.items() if k not in HIDDEN}, mark=mark(m))


def hint(cfg, task):
    """For a refused task that names an S3 address the project's settings don't allow, or ""."""
    for address in s3.ADDRESS.findall(task):
        address = address.rstrip(".,;:!?)]}*")
        if address.lower() != "s3://" and not config.upload_destination(cfg, address):
            return (f"Baton can put pictures on S3 itself, from a card with a button, but this project doesn't allow {address} yet. "
                    "Add its folder to upload_destinations in this project's .baton.json, and ask again.")
    return ""


def _start(name, argv, folder, terminal):
    from . import terminals  # not at the top, because terminals imports chats
    terminals.start_program(name, argv, folder, terminal)


def _ending(terminal):
    from . import terminals
    return terminals.ending(terminal)


def _close(terminal):
    from . import terminals
    terminals.close(terminal)


def _thread(work):
    threading.Thread(target=work, daemon=True).start()


class Uploads:
    def __init__(self, mine, clock=time.time):
        self.chats, self.clock = mine, clock
        self.following = {}  # (chat id, message id) -> what its follower has as its own
        # Tests put others in place of these
        self.start, self.ending, self.close, self.same, self.thread, self.pause = _start, _ending, _close, s3.same, _thread, time.sleep

    # Making cards. All of these are called with the chats' lock held
    def take(self, chat, asks, taken=()):
        """Make the cards the chat model asked for. Returns ({its id: the card's ref}, [what's wrong]). taken: ids that mean something else."""
        refs, wrong, new = {}, [], False
        for ask in asks:
            if ask["id"] in refs or ask["id"] in taken:
                wrong.append(f"the id {onward.quote(chats.short(ask['id'], 40))} is used twice")
                continue
            try:
                m, fresh = self.card(chat, *self.look(chat, ask["file"], ask["to"]), ask["id"])
            except (s3.Problem, OSError) as e:
                wrong.append(self.plainly(e))
                continue
            refs[ask["id"]], new = ref(m), new or fresh
        if new:
            self.chats.heard(chat, "upload")
        return refs, wrong

    def asked(self, chat, task):
        """What a task itself says about pictures: (the refs of its cards, whether it asks for nothing else, None), or what's wrong. A card
        is made for every picture it literally asks to upload, or for none of them."""
        files, only = s3.find(task, chat["project"], self.chats.watch.config(chat["project"]))
        try:
            looked = [self.look(chat, f["file"], f["to"]) for f in files]
            made = [self.card(chat, *x) for x in looked]
        except (s3.Problem, OSError) as e:
            return [], False, self.plainly(e)
        if any(fresh for _, fresh in made):
            self.chats.heard(chat, "upload")
        mine = {m["to"]: m for m, _ in made}
        return [ref(m) for m in {**mentioned(chat, task), **mine}.values()], only, None

    @staticmethod
    def plainly(e):
        return (str(e) if isinstance(e, s3.Problem) else f"baton couldn't keep a copy of the picture: {e.strerror}").rstrip(".")

    def look(self, chat, file, to):
        got = s3.take(file, chat["project"])
        return got, s3.destination(self.chats.watch.config(chat["project"]), to, got["name"], got["type"])

    def card(self, chat, got, place, name=None):
        """(the card for these bytes and this destination, whether it's a new one)."""
        for m in reversed(cards(chat)):
            if (m["to"], m["public"], m["sha256"]) != (place["to"], place["public"], got["sha256"]) or m["state"] == "declined":
                continue
            if m["state"] == "live" and self.another_since(m):
                continue
            if m["state"] in OPEN:  # the same picture, maybe from another place now
                m.update({k: got[k] for k in ("path", "file", "name")}, text=self.says(got, place))
            m["upload"] = name or m["upload"]
            self.chats.save(chat)
            return m, False
        stored = self.keep(chat, got)
        with self.chats.together(chat):
            m = self.chats.add(chat, "upload", upload=name, stored=stored, to=place["to"], public=place["public"], state="ready", sent=False, replace=False,
                               error="", terminal=None, text=self.says(got, place), **self.facts(got))
            m["upload"] = name or m["id"]
        return m, True

    @staticmethod
    def facts(got):
        return {k: got[k] for k in ("name", "file", "path", "sha256", "size", "width", "height", "type")}

    @staticmethod
    def says(got, place):
        return f"Upload {got['name']} to {place['to']}"

    def another_since(self, m):
        """Whether another picture went to this card's address at some time, so that what is live there now isn't sure."""
        return any(other["to"] == m["to"] and other["sha256"] != m["sha256"] and (other["sent"] or other["state"] == "live")
                   for chat in self.chats.all.values() for other in cards(chat))

    # Baton's own copy
    def keep(self, chat, got):
        name = f"upload-{chat['count'] + 1}-{secrets.token_hex(4)}.{s3.TYPES[got['type']][0]}"
        pictures.save(pictures.private_folder(self.path(chat["id"], "")) / name, got["data"])
        return name

    def path(self, chat_id, name):
        return (self.chats.folder / chat_id / name).absolute()  # aws runs in another folder than this

    def kept(self, chat_id, name, sha256):
        """The bytes of the copy, or None when it's gone or isn't what the card is about."""
        try:
            data = self.path(chat_id, name).read_bytes()
        except OSError:
            return None
        return data if hashlib.sha256(data).hexdigest() == sha256 else None

    def picture(self, project, chat_id, message_id):
        """(its type, its bytes), for the preview on the card."""
        with self.chats.lock:
            m = self.one(self.chats.get(project, chat_id), message_id)
            kind, name, sha256 = m["type"], m["stored"], m["sha256"]
        data = self.kept(chat_id, name, sha256)
        if data is None:
            raise chats.No("Baton's copy of that picture is gone.")
        return kind, data

    # Your clicks
    @staticmethod
    def one(chat, message_id):
        m = next((m for m in cards(chat) if m["id"] == message_id), None)
        if not m:
            raise chats.No("That upload isn't in this chat.")
        return m

    def act(self, project, chat_id, message_id, do, given):
        """A button on a card. Only the page can ask for this. given is the mark the page got with the card."""
        with self.chats.lock:
            chat = self.chats.get(project, chat_id)
            m = self.one(chat, message_id)
            if do not in FROM:
                raise chats.No("That isn't something this card can do.")
            if given != mark(m):
                raise chats.No("This card changed since the page showed it, so nothing was done. Look at it again.")
            if m["state"] not in FROM[do] or (do == "check" and not m["sent"]):
                raise chats.No("That can't be done with this card now.")
            self.chats.deleting.free(chat)
            if do == "decline":
                self.change(chat, m, state="declined", error="")
            elif do == "check":
                self.change(chat, m, state="verifying", error="")
                self.follow(chat, m)
            else:
                self.send(chat, m, do == "replace")
            if onward.on(chat):
                self.chats.onward.answered_waits(chat)
                self.chats.save(chat)

    def change(self, chat, m, **fresh):
        m.update(fresh)
        chat["updated"] = self.clock()
        self.chats.save(chat)

    def send(self, chat, m, replace):
        try:
            got, place = self.look(chat, m["path"], m["to"])
            if (got["sha256"], place["public"]) != (m["sha256"], m["public"]):
                self.refresh(chat, m, got, place)
            if self.kept(chat["id"], m["stored"], m["sha256"]) is None:
                m["stored"] = self.keep(chat, got)
        except (s3.Problem, OSError) as e:
            raise chats.No(f"Nothing was sent: {self.plainly(e)}.")
        old, terminal = m["terminal"], runs.new_id()
        argv = s3.command(place["bucket"], place["key"], self.path(chat["id"], m["stored"]), m["type"], replace=replace, cache_control=place["cache_control"])
        self.change(chat, m, state="uploading", replace=replace, error="", terminal=terminal)
        self.follow(chat, m, argv, old)

    def refresh(self, chat, m, got, place):
        """The picture or its public address isn't what you saw, so you look at it again first."""
        what = "picture" if got["sha256"] != m["sha256"] else "public address"
        old, stored = m["stored"], self.keep(chat, got)
        self.change(chat, m, stored=stored, public=place["public"], state="ready", sent=False, replace=False, error="", terminal=None,
                    text=self.says(got, place), **self.facts(got))
        self.path(chat["id"], old).unlink(missing_ok=True)
        raise chats.No(f"The {what} changed since this card was made, so nothing was sent. The card shows it as it is now. Look at it again first.")

    # Following an upload
    def tick(self):
        """Once a second, with the chats' lock held: carry on with what a restart left without a follower."""
        for chat in self.chats.all.values():
            for m in moving(chat):
                if (chat["id"], m["id"]) not in self.following:
                    self.follow(chat, m)

    def follow(self, chat, m, argv=None, old=None):
        """Start the thread that sees an upload through. argv: what it has to start first. old: the terminal of the try before."""
        key, own = (chat["id"], m["id"]), object()
        terminal = m["terminal"]
        self.following[key] = own

        def work():
            try:
                self.see_through(*key, terminal, argv, old)
            except Exception as e:
                traceback.print_exc()
                self.settle(*key, terminal, state="failed", sent=True, error=f"Baton hit a mistake of its own: {type(e).__name__}. {LOST}")
            finally:
                with self.chats.lock:
                    if self.following.get(key) is own:  # you may have pressed a button again already
                        del self.following[key]
        try:
            self.thread(work)
        except RuntimeError:  # no thread to be had. The next tick looks what became of it
            self.following.pop(key, None)

    def see_through(self, chat_id, message_id, terminal, argv, old):
        with self.chats.lock:
            chat = self.chats.all.get(chat_id)
            m = chat and next((m for m in moving(chat) if m["id"] == message_id and m["terminal"] == terminal), None)
            if not m:
                return
            m, project, came = dict(m), chat["project"], None
        if argv:
            if old:
                self.let_go(old)
            try:
                self.start(f"Upload {m['name']}", argv, project, terminal)
            except (chats.No, OSError) as e:
                self.settle(chat_id, message_id, terminal, state="failed", error=str(e))  # aws never ran
                return
        if m["state"] == "uploading":
            ended = self.wait(terminal)
            if not ended:
                self.settle(chat_id, message_id, terminal, state="failed", sent=True, error=LOST)
                return
            came = s3.outcome(ended)
            if came == "sent":
                if not self.settle(chat_id, message_id, terminal, state="verifying", sent=True):
                    return
            elif came != "exists":
                unseen = ended["code"] is None and "nobody saw" in ended["problem"]  # as terminals.ending() says it
                self.settle(chat_id, message_id, terminal, state="failed", error=came[1] + (f"\n{LOST}" if unseen else ""), **({"sent": True} if unseen else {}))
                return
        data = self.kept(chat_id, m["stored"], m["sha256"])
        why = COPY_GONE if data is None else self.same(m["public"], data)
        if why is None:
            if self.settle(chat_id, message_id, terminal, state="live", error="") and terminal:
                self.let_go(terminal)
        elif came == "exists":
            self.settle(chat_id, message_id, terminal, state="exists", error=why)
        else:
            self.settle(chat_id, message_id, terminal, state="failed", sent=True, error=why)

    def wait(self, terminal):
        """How the program in this terminal ended, or None when nobody can say any more."""
        since = None
        while True:
            try:
                ended, since = self.ending(terminal), None
                if ended:
                    return ended
            except chats.No:  # closed, or only unreadable right now
                since = time.monotonic() if since is None else since
                if not (runs.home() / "terminals" / str(terminal)).is_dir() or time.monotonic() - since > PATIENCE:
                    return None
            self.pause(LOOK)

    def settle(self, chat_id, message_id, terminal, **fresh):
        """Note how this try stands. Returns whether the card was still about it."""
        with self.chats.lock:
            chat = self.chats.all.get(chat_id)
            m = chat and next((m for m in moving(chat) if m["id"] == message_id and m["terminal"] == terminal), None)
            if not m:
                return False
            self.change(chat, m, **fresh)
            if m["state"] in OPEN:
                self.chats.heard(chat, "upload")
            return True

    def let_go(self, terminal):
        try:
            self.close(terminal)
        except (chats.No, OSError):
            pass  # it's gone, or you can still close it yourself
