"""Seat and move one conversation's staff on a resizable office floor."""

from dataclasses import dataclass, field, replace
from math import hypot

from ...agent_names import MAX_AVATAR, name_key
from ..i18n import tr
from .model import Device, Snapshot, Worker


_REPORT_X = 454
_ENDED = ("error", "stopped", "unknown")


@dataclass(frozen=True)
class Zone:
    device: Device
    x: float
    w: float
    count: int

    @property
    def theme(self):
        return self.device.theme

    @property
    def cx(self):
        return self.x + self.w / 2

    @property
    def rug_width(self):
        return self.w - min(24 if self.w >= 240 else 12, self.w / 5)


@dataclass
class Desk:
    x: float
    y: float
    scale: float
    direction: int
    lane: float
    device: str
    slot: int
    style: int
    key: str = ""
    busy: bool = False
    occupied: bool = False
    online: bool = True
    overloaded: bool = False


@dataclass
class Person:
    key: str
    name: str
    style: int
    x: float = 0
    y: float = 0
    scale: float = 1
    direction: int = 1
    pose: str = "idle"
    text: str = ""
    updated: float = 0.
    reporting: bool = False
    sidestep: float = 0.
    marker: str = ""
    progress: float = 0.

    def sit(self, desk):
        desk.occupied = True
        self.sidestep = 0.
        self.x, self.y = desk.x, desk.y
        self.scale, self.direction = desk.scale, desk.direction
        self.pose = "work" if desk.busy else "idle"


def _places(zone):
    """Add rows *between* the first two rows, keeping all four corners."""
    width = zone.w - min(16 if zone.w >= 240 else 12, zone.w / 5)
    capacity = max(4, zone.count)
    cols = rows = 2
    cells = [(0, 0), (0, 1), (1, 0), (1, 1)]
    while len(cells) < capacity:
        # Six rows leave 29 units between heads for compact speech. Add
        # columns while paired seats can still be picked on a small screen.
        next_pitch = width / (cols + 1)
        if (rows >= 6 and next_pitch >= 4.5) or next_pitch / 140 > 174 / (94 * (rows + 1)):
            cells.extend((cols, row) for row in range(rows))
            cols += 1
        else:
            cells.extend((col, rows) for col in range(cols))
            rows += 1
    pitch = width / cols
    step = 110 / (rows - 1) if rows <= 3 else min(174 / rows, 169 / (rows - 1))
    scale = min(.76, pitch / 140, step / 94)
    for slot, (col, line) in enumerate(cells[:capacity]):
        row = (0 if not line else rows - 1) if line < 2 else line - 1
        direction = 1 if col % 2 else -1
        # Chairs face away from the central aisle shared by this pair of columns.
        lane = zone.cx + (2 * (col // 2) + 1 - cols / 2) * pitch
        x = lane + direction * pitch * 2 / 7
        y = 278 - (rows - 1 - row) * step
        yield Desk(x, y, scale, direction, lane, zone.device.key, slot, slot + 1,
                   online=zone.device.online, overloaded=zone.device.overloaded)


def _layout(devices, workers, previous, busy):
    groups = {dev.key: [] for dev in devices}
    for worker in workers:
        groups[worker.device].append(worker)
    zones = []
    desks = [Desk(360, 394, 1, 1, _REPORT_X, "boss", 0, 0, "boss", busy)]
    for index, device in enumerate(devices):
        group = groups[device.key]
        width = 720 / len(devices)
        zone = Zone(device, index * width, width, len(group))
        zones.append(zone)
        places = list(_places(zone))
        # A new list order or a vacant chair must not swap existing workers.
        owners = {}
        waiting = []
        for worker in group:
            old = previous.get(worker.key)
            if old and old.device == device.key and old.slot < len(places):
                owners[old.slot] = worker
            else:
                waiting.append(worker)
        free = (d.slot for d in places if d.slot not in owners)
        owners.update(zip(free, waiting))
        for slot, worker in owners.items():
            places[slot].key = worker.key
            places[slot].busy = device.online and worker.status == "running"
        desks.extend(places)
    return zones, desks


def _path(points):
    """Time straight runs by their distance, skipping zero-length segments."""
    start = points[0]
    elapsed = 0
    for x, y in points[1:]:
        dx, dy = x - start[0], y - start[1]
        duration = hypot(dx, dy) / 120
        if duration:
            direction = (1 if dx > 0 else -1) if dx else (0 if dy > 0 else 2)
            yield elapsed, duration, *start, dx, dy, direction
            elapsed += duration
        start = x, y


class _Walk:
    """One leg only. Reaching the end never consumes time from the next pose."""

    def __init__(self, person, aisle, goal, scale):
        self.goal = goal
        self.aisle = aisle
        self.start, self.scale = person.scale, scale
        points = [(person.x, person.y)]
        if person.y < 300:
            points.append((aisle, person.y))
            if aisle == goal[0][0] and len(goal) > 1:
                # A colleague on the same aisle needs no detour to the exit.
                goal = goal[1:]
        if points[-1][0] != goal[0][0]:
            points.append((points[-1][0], 318))
        points.extend(goal)
        self.path = tuple(_path(points))
        self.duration = sum(segment[1] for segment in self.path)
        self.elapsed = 0.

    def advance(self, person, dt):
        self.elapsed += dt
        if self.elapsed >= self.duration:
            person.x, person.y = self.goal[-1]
            person.scale = self.scale
            return True
        person.scale = self.start + (self.scale - self.start) * self.elapsed / self.duration
        for offset, duration, x, y, dx, dy, direction in reversed(self.path):
            if self.elapsed >= offset:
                f = (self.elapsed - offset) / duration
                person.pose, person.direction = "walk", direction
                person.x, person.y = x + dx * f, y + dy * f
                # A new assignment can interrupt the last few steps into a
                # chair. Turn back to this aisle, not the original doorway.
                if dy:
                    self.aisle = x
                elif y < 300 and offset == self.path[-1][0]:
                    self.aisle = self.goal[0][0]
                break
        return False


@dataclass
class _Visit:
    key: str
    peer: str
    text: str
    turn: str
    final: bool
    order: int
    speaker: Worker
    booked: bool = False
    next_seat_time: float = 0.
    duration: float = 0.


@dataclass
class _Schedule:
    positions: dict = field(default_factory=dict)
    hosts: dict = field(default_factory=dict)
    expected: set = field(default_factory=set)
    pending: int = 0


@dataclass
class _Completion:
    turn: str
    updated: float
    published: bool
    status: str = "done"
    started: float = 0.

    def followed_by(self, worker):
        # Child starts are whole Unix seconds, while the store timestamps
        # a completion with fractions. Another job can start in that same
        # second. Require two distinct known starts to resolve the overlap.
        return (worker.started > self.updated or
                (0 < self.started < worker.started == int(self.updated) and worker.updated > self.updated))


@dataclass(frozen=True)
class Arrivals:
    """A floor checkpoint carries IDs only. Words always come from a new read."""

    workers: frozenset = frozenset()
    finished: frozenset = frozenset()
    pending: frozenset = frozenset()
    withdrawals: frozenset = frozenset()

    def baseline(self, state):
        # After a failed read, previous visits may no longer be public. Only
        # present fresh, still-authorized records with the correct addressee.
        withdrawn = {(turn, key) for turn, key, _ in state.withdrawals - self.withdrawals}

        def settled(worker):
            identity = worker.turn, worker.key
            peer = worker.peer or "boss"
            if identity in withdrawn or (worker.turn, peer) in withdrawn:
                return True
            if (worker.turn, worker.key, peer) in self.pending:
                return False
            if worker.turn != state.turn:
                return True
            if worker.status == "done" or worker.status in _ENDED:
                return identity in self.finished
            return identity in self.workers

        return replace(state, workers=tuple(filter(settled, state.workers)),
                       reports=tuple(filter(settled, state.reports)),
                       endings=tuple(filter(settled, state.endings)))


@dataclass
class _Actor:
    worker: Worker
    person: Person
    visits: list = field(default_factory=list)
    walk: _Walk = None
    aisle: float = 0.
    hold: float = 0.
    leaving: bool = False
    signal: tuple = ()
    exit_x: float = 0.
    default_style: int = 1
    seat_time: float = 0.
    brisk: bool = False

    def return_to_desk(self, duration=.36):
        # A follow-up can finish before the previous result has even been
        # read. Put the return to the chair between those two visits so
        # the previous speaker is neither interrupted nor replayed.
        if self.visits:
            self.visits[-1].next_seat_time = duration
        else:
            self.seat_time = duration
        self.exit_x = 0.

    def assign(self, worker):
        # A completion without the temporary tool hint belongs at the last
        # observed machine, even if the turn default is somewhere else.
        if (self.worker.turn == worker.turn and self.worker.observed_device
                and not worker.observed_device):
            worker = replace(worker, device=self.worker.device, observed_device=True)
        self.worker = worker
        # An automatic portrait follows a named employee across conversations.
        # Anonymous workers keep their local slot while the roster reorders.
        style = self.default_style
        if worker.employee_id:
            style = 1 + int(worker.employee_id[:8], 16) % MAX_AVATAR
        self.person.style = worker.avatar or style

    def caption(self):
        if self.worker.status == "done":
            return tr("已完成")
        if self.leaving and self.worker.status not in _ENDED:
            return ""
        return self.worker.text

    def publish(self, text):
        visit = self.visits[-1]
        if text and text != visit.text:
            visit.text = text
            visit.duration = 0.
            # Time spent showing the placeholder must not consume the
            # reading time of a public result that just arrived.
            if visit is self.visits[0]:
                self.hold = 0.


def _mark_names(actors, boss):
    """A name can be reassigned while its previous owner is still reporting."""
    groups = {}
    for actor in actors:
        groups.setdefault(name_key(actor.person.name), []).append(actor)
    # Reserve real names first, including literal suffixes such as "Alex #2".
    boss_key = name_key(boss.name)
    reserved = set(groups) | {boss_key}
    for key, group in groups.items():
        if key != boss_key:
            primary = min(group, key=lambda a: (a.leaving, not a.worker.assigned_name, bool(a.person.marker)))
            primary.person.marker = ""
            group.remove(primary)
        # Keep existing numbers stable as other workers walk off screen.
        number = 2
        for actor in sorted(group, key=lambda a: not a.person.marker):
            person = actor.person
            while not person.marker or name_key(person.name + person.marker) in reserved:
                person.marker = f" #{number}"
                number += 1
            reserved.add(name_key(person.name + person.marker))


def _pass_in_aisle(actors, dt):
    """Make space for a passing face without changing visit destinations."""
    walkers = []
    for actor in actors:
        p = actor.person
        if p.pose not in ("walk", "stand"):
            p.sidestep = 0.
            continue
        # Two workers can be walking in the same direction, one headed
        # for a chair and one for the report line. Prefer the chair side
        # for the former even when their feet are on exactly the same row.
        target = actor.walk.goal[-1][1] if actor.walk else 318
        walkers.append((p, target))
    towards_desks, towards_phones = {}, {}
    lane = [(p, target) for p, target in walkers if abs(p.y - 318) < 31]
    lane.sort(key=lambda item: (item[0].y, item[1]))
    for i, (back, _) in enumerate(lane):
        for j in range(i + 1, len(lane)):
            front = lane[j][0]
            gap = front.y - back.y
            if gap >= 30:
                break
            distance = abs(front.x - back.x)
            if distance >= 80 or (front.pose == back.pose == "stand"):
                continue
            # Start yielding before the bodies meet. Bound the displacement
            # even when several arrivals pass the same person together.
            weight = min(1., (80 - distance) / 55)
            amount = (15 - gap / 2) * weight * weight * (3 - 2 * weight)
            towards_desks[back.key] = max(towards_desks.get(back.key, 0.), amount)
            towards_phones[front.key] = max(towards_phones.get(front.key, 0.), amount)
    step = 180 * dt
    for p, _ in walkers:
        # A third walker between two others can stay in the middle.
        goal = towards_phones.get(p.key, 0.) - towards_desks.get(p.key, 0.)
        # Bend the cross aisle toward the desks above the reporting spot.
        # Both lanes follow the bend, so passing colleagues stay separated.
        # Taper to zero before a chair or a visitor reaches its destination.
        bend = max(0., min(1., (176 - abs(p.x - _REPORT_X)) / 64, 1 - abs(p.y - 318) / 36))
        goal -= 12 * bend
        p.sidestep += max(-step, min(step, goal - p.sidestep))


class _Stage:
    """The live roster can change much faster than an on-screen visit."""

    def __init__(self):
        self.zones, self.desks, self.people = [], [], []
        self._snapshot = None
        self._homes = {}
        self._actors = {}
        self._queue = []
        self._finished = {}
        self._live_turns = {}
        self._style = 0
        self._order = 0
        self._last = 0.
        self._gap = 0.
        self.presented = None

    def _add(self, worker, fresh=False):
        self._style += 1
        person = Person(worker.key, worker.name, self._style)
        actor = _Actor(worker, person, default_style=self._style, seat_time=0. if fresh else .36)
        actor.assign(worker)
        self._actors[worker.key] = actor
        if fresh and worker.peer:
            actor.signal = (worker.turn, worker.peer, worker.peer_at or worker.updated)
        return actor

    def _visit(self, actor, worker):
        # A live send, the completion and the public result may be three
        # separate reads of the same report. Upgrade it in place, even in line.
        final = worker.status == "done"
        peer = worker.peer or "boss"
        stamp = (worker.turn, peer, worker.peer_at or worker.updated)
        last = actor.visits[-1] if actor.visits else None
        # A public send can still be waiting in line when this worker
        # finishes. Only merge the same receipt or a verbatim duplicate.
        if (final and last and not last.final and last.turn == worker.turn and last.peer == peer
                and (actor.signal == stamp or not worker.peer_at and worker.text and last.text == worker.text)):
            last.final = True
            actor.publish(worker.text)
            actor.signal = stamp
            return
        if actor.signal == stamp and not (final and worker.text):
            return
        actor.signal = stamp
        self._order += 1
        # An ID may resume in another turn before this visit is spoken.
        # Keep enough public identity to finish an unrelated older visit
        # if that later assignment is withdrawn. Keep one copy of the text.
        visit = _Visit(worker.key, peer, worker.text, worker.turn, final, self._order,
                       replace(actor.worker, text=""))
        actor.visits.append(visit)
        if peer == "boss":
            self._queue.append(visit)

    def _result(self, actor, worker, job):
        """Join a delayed public result to its completion, not a prior send."""
        if not worker.text:
            return
        peer = worker.peer or "boss"
        last = actor.visits[-1] if actor and actor.visits else None
        if last and last.final and last.turn == job.turn:
            if not job.published and last.peer == "boss" and not last.text and peer != "boss":
                # The placeholder assumed the boss. A nested worker may
                # actually be reporting to a colleague. Keep its place in
                # the worker's sequence, but free the boss's queue slot.
                self._queue.remove(last)
                last.peer = peer
            if last.peer == peer:
                actor.publish(worker.text)
                job.published = True
        if not job.published:
            # A prior visit was to somebody else, or the placeholder was
            # already spoken. Deliver the actual result exactly once.
            actor = actor or self._add(worker)
            actor.leaving = True
            self._visit(actor, worker)
            job.published = True

    def _withhold(self, blocked):
        """Withdraw a suspended or queued caption if its visibility changed."""
        def hidden(turn, key):
            return (turn, "") in blocked or (turn, key) in blocked

        for key, job in tuple(self._finished.items()):
            if hidden(job.turn, key):
                del self._finished[key]
        for key, actor in tuple(self._actors.items()):
            kept = [v for v in actor.visits if not hidden(v.turn, key) and not hidden(v.turn, v.peer)]
            if hidden(actor.worker.turn, key):
                if not kept:
                    del self._actors[key]
                    continue
                actor.assign(kept[-1].speaker)
                actor.signal = ()
                # Cancel the return scheduled for the withdrawn assignment,
                # but finish any earlier arrival already under way.
                kept[-1].next_seat_time = 0.
            if actor.visits and (not kept or kept[0] is not actor.visits[0]):
                actor.hold = 0.
            actor.visits = kept
        self._queue = [v for v in self._queue if v.key in self._actors and not hidden(v.turn, v.key)]
        if self.presented is not None:
            self.presented = set()

    def sync(self, snapshot: Snapshot, t, *, animate=True, arrivals=None):
        if animate and arrivals is not None:
            self.sync(arrivals.baseline(snapshot), t, animate=False)
        previous = self._snapshot
        if (previous is None or snapshot.chat != previous.chat or snapshot.origin != previous.origin
                or not animate):
            self.__init__()
            self._last = t
            self._snapshot = snapshot
            if snapshot.turn and (snapshot.busy or snapshot.receiving or snapshot.workers):
                self._live_turns[snapshot.turn] = t
            for worker in snapshot.workers:
                self._add(worker, fresh=True)
            # Historical completions must not play on open or reconnect.
            self._finished = {w.key: _Completion(w.turn, w.updated, True, w.status, w.started)
                              for w in (*snapshot.reports, *snapshot.endings)}
            self._arrange(fresh=True)
            return True
        if snapshot == previous:
            return False
        # The chat watch can advance before the separately polled agent
        # list. Expire old handoffs even if the following turn runs for
        # a long time. Visits already on the floor remain scheduled.
        if snapshot.turn != previous.turn and previous.turn in self._live_turns:
            self._live_turns[previous.turn] = t
        self._live_turns = {turn: end for turn, end in self._live_turns.items()
                            if turn == snapshot.turn or t - end < 8.}
        if snapshot.turn != previous.turn:
            self._finished = {key: job for key, job in self._finished.items()
                              if key in self._actors or job.turn in self._live_turns
                              or job.turn in (previous.turn, snapshot.turn)}
        if snapshot.turn and (snapshot.busy or snapshot.receiving or snapshot.workers):
            self._live_turns[snapshot.turn] = t
        self._snapshot = snapshot
        # The boss's words and typing dots are painted directly by the view.
        # Do not reseat staff or reschedule visits for each streamed fragment.
        if (snapshot.turn == previous.turn and snapshot.busy == previous.busy
                and snapshot.devices == previous.devices and snapshot.workers == previous.workers
                and snapshot.reports == previous.reports and snapshot.endings == previous.endings
                and snapshot.withheld == previous.withheld and snapshot.withdrawals == previous.withdrawals):
            return False
        blocked = snapshot.withheld - previous.withheld
        # A fresh marker invalidates any earlier speech even when the
        # current row already describes a public follow-up. An expired
        # preview, an omitted row or a repeated marker does not.
        blocked |= {(turn, key) for turn, key, _ in snapshot.withdrawals - previous.withdrawals}
        if blocked:
            self._withhold(blocked)
        for actor in self._actors.values():
            actor.leaving = True
        for worker in snapshot.workers:
            actor = self._actors.get(worker.key) or self._add(worker)
            if actor.worker.turn != worker.turn or actor.worker.status in (*_ENDED, "done"):
                actor.return_to_desk()
                actor.brisk = False
            actor.assign(worker)
            actor.leaving = False
            actor.exit_x = 0.
            self._finished.pop(worker.key, None)

        # The feed is newest-first. Process the whole batch before choosing a
        # speaker, including short tasks that were never observed as running.
        events = (*snapshot.workers, *snapshot.reports, *snapshot.endings)
        for worker in sorted(reversed(events), key=lambda w: w.peer_at or w.updated):
            key = worker.key
            actor = self._actors.get(key)
            if worker.status != "done" and worker.status not in _ENDED:
                if worker.peer:
                    self._visit(actor, worker)
                continue
            if actor and not actor.leaving:
                continue
            # A follow-up may start and finish between two polls.
            job = self._finished.get(key)
            followup = job and job.followed_by(worker)
            same_job = (job and job.turn == worker.turn and job.status == worker.status
                        and not followup)
            if (worker.turn != snapshot.turn and worker.turn not in self._live_turns
                    and not (actor and actor.worker.turn == worker.turn)
                    and not (arrivals and (worker.turn, key, worker.peer or "boss") in arrivals.pending)):
                continue
            if same_job:
                if actor and worker.updated >= actor.worker.updated:
                    actor.assign(worker)
                if worker.status == "done":
                    self._result(actor, worker, job)
                continue
            self._finished[key] = _Completion(worker.turn, worker.updated, bool(worker.text),
                                              worker.status, worker.started)
            # Unresolved metadata alone is not evidence that work took place.
            if not actor and worker.status in _ENDED and (worker.status == "unknown" or not worker.started):
                continue
            fast = not actor or actor.worker.turn != worker.turn or bool(actor.seat_time)
            actor = actor or self._add(worker)
            if worker.status == "done" and (actor.worker.turn != worker.turn or followup):
                # Both edges of a short follow-up can land in one read.
                actor.return_to_desk()
                fast = True
            actor.assign(worker)
            actor.leaving = True
            actor.brisk = fast or bool(worker.started and 0 <= worker.updated - worker.started <= 3)
            if worker.status == "done":
                self._visit(actor, worker)
            else:
                # A failed delivery may revoke an earlier success before its
                # queued report is shown. Preserve unrelated visits.
                last = actor.visits[-1] if actor.visits else None
                if (job and job.status == "done" and not followup and last
                        and last.final and last.turn == job.turn == worker.turn):
                    actor.visits.pop()
                    if last.peer == "boss":
                        self._queue.remove(last)
                    if not actor.visits:
                        actor.hold = 0.
                actor.return_to_desk(.85)

        # A delayed nested result may arrive after its recipient walked out.
        # Bring back only that listener, without replaying their own report.
        missing = {(v.turn, v.peer) for a in self._actors.values() for v in a.visits
                   if v.peer != "boss" and v.peer not in self._actors}
        if missing:
            for worker in snapshot.reports:
                if (worker.turn, worker.key) in missing:
                    self._add(worker).leaving = True
        self._arrange()
        return True

    def _arrange(self, fresh=False):
        # A worker retains their chair until they are outside the room.
        # A disconnected extra device may have vanished in the meantime.
        snapshot = self._snapshot
        keys = {d.key for d in snapshot.devices}
        workers = []
        for actor in self._actors.values():
            worker = actor.worker
            if worker.device not in keys:
                worker = replace(worker, device="server")
            if actor.leaving:
                replay = actor.seat_time > 0 and worker.status == "done" and (worker.started or worker.text)
                worker = replace(worker, status="running" if replay else "idle")
            workers.append(worker)
        self.zones, self.desks = _layout(snapshot.devices, workers, self._homes, snapshot.busy)
        homes = {d.key: d for d in self.desks if d.key}
        boss = Person("boss", tr("老板 · 当前会话"), 0)
        boss.sit(homes["boss"])
        self.people = [boss]
        arrivals = [0, 0]
        for key, actor in self._actors.items():
            person, home = actor.person, homes[key]
            person.name, person.updated = actor.worker.name, actor.worker.updated
            home.style = person.style
            self.people.append(person)
            old = self._homes.get(key)
            if fresh:
                person.sit(home)
                actor.aisle = home.lane
                person.text = actor.worker.text
            elif not old:
                # Stagger each doorway without repeating the same seven
                # positions or extending a large batch far off screen.
                right = home.x > 360
                rank = arrivals[right]
                arrivals[right] += 1
                gap = 105 + 18 * rank / (1 + rank / 14)
                person.x = 720 + gap if right else -gap
                person.y, person.scale = 318, max(.56, home.scale)
                actor.aisle = person.x
            elif person.pose in ("work", "idle") and old.device == home.device:
                # Reflow a seated person with their own chair. Only changing
                # devices should send them across the room.
                person.sit(home)
                actor.aisle = home.lane
        _mark_names(self._actors.values(), boss)
        self._homes = homes
        if not fresh:
            self._advance(0.)

    def _schedule(self):
        """Pair available colleagues without interrupting a visit in flight."""
        plan = _Schedule()
        for index, visit in enumerate(self._queue):
            plan.positions.setdefault(visit.key, index)
        calls = []
        for actor in self._actors.values():
            plan.pending += len(actor.visits)
            # Retain a host even if their visitor has another action first.
            for visit in actor.visits:
                if visit.peer != "boss":
                    plan.expected.add(visit.peer)
            if actor.visits and actor.visits[0].peer != "boss":
                calls.append(actor.visits[0])

        # Reserve both people and the shared aisle position. Reciprocal
        # visits take turns, while unrelated pairs can meet in parallel.
        occupied, spots = set(), set()
        for visit in sorted(calls, key=lambda v: (not v.booked, v.order)):
            if visit.key in occupied or visit.peer in occupied:
                continue
            host = self._actors.get(visit.peer)
            if not host or host.person.reporting:
                continue
            first = host.visits[0] if host.visits else None
            if first and first.peer == "boss" and first.order < visit.order:
                continue
            target = self._homes[visit.peer]
            spot = target.lane, target.y
            if spot not in spots:
                visit.booked = True
                plan.hosts[visit.peer] = visit
                occupied.update((visit.key, visit.peer))
                spots.add(spot)
        return plan

    def _route(self, actor, plan):
        """Return the destination, pose and size for one visible action."""
        person = actor.person
        home = self._homes[person.key]
        desk = ((home.lane, 318), (home.lane, home.y), (home.x, home.y)), "sit", home.scale
        visit = actor.visits[0] if actor.visits else None
        # Finish an observed arrival before leaving. If the roster dropped
        # this worker before a terminal state reached us, the chair stays
        # idle with no invented result. Explicit withdrawals bypass the walk.
        if actor.seat_time > 0:
            return desk
        if person.key in plan.hosts:
            # Stay at (or return to) the desk while receiving a colleague.
            return desk
        if visit and visit.peer == "boss":
            place = plan.positions[person.key]
            if place == 0 and self._gap <= 0:
                return ((_REPORT_X, 318), (_REPORT_X, 384)), "talk", .86
            # Only the front of a long line leaves their desks. There is no
            # cap on the number of reports retained behind these positions.
            slot = place if self._gap <= 0 else place + 1
            if slot <= 4:
                return ((507 + slot * 44, 318),), "stand", .73
        elif visit:
            target = self._homes.get(visit.peer)
            if not target:
                actor.visits.pop(0)
                actor.hold = 0.
            elif plan.hosts.get(visit.peer) is visit:
                return ((target.lane, 318), (target.lane, target.y)), "talk", target.scale
        elif actor.leaving and person.key not in plan.expected:
            if not actor.exit_x:
                actor.exit_x = -135 if person.x < 360 or person.y > 328 else 820
            return ((actor.exit_x, 318),), "exit", .78
        return desk

    def _move(self, actor, plan, dt, speed):
        person = actor.person
        person.reporting = False
        person.progress = 0.
        home = self._homes[person.key]
        goal, action, scale = self._route(actor, plan)
        if actor.leaving and actor.seat_time <= 0:
            home.busy = False
        if actor.brisk:
            speed = max(speed, 3.4)
        if (person.x, person.y) != goal[-1]:
            if not actor.walk or actor.walk.goal != goal:
                if person.direction in (0, 2) or person.pose == "talk":
                    actor.aisle = person.x
                actor.walk = _Walk(person, actor.aisle, goal, scale)
            home.occupied = False
            if action == "exit":
                # The last worker can still be heading for the door after
                # the line clears. Keep that walk brisk without skipping it.
                speed = max(speed, 1.9)
            if not actor.walk.advance(person, dt * speed):
                actor.aisle = actor.walk.aisle
                # Take the actual activity with the worker. A result is
                # quoted only at its destination. Never invent dialogue.
                person.text = "" if action in ("stand", "exit") else actor.caption()
                return
        actor.walk = None
        person.scale = scale
        if action == "exit":
            return "exit"
        if action == "sit":
            actor.exit_x = 0.
            person.sit(home)
            actor.aisle = home.lane
            person.text = actor.caption() if not actor.leaving or actor.seat_time > 0 else ""
            actor.seat_time = max(0., actor.seat_time - dt)
            return
        home.occupied = False
        person.direction = -1
        if action == "stand":
            person.pose, person.text = "stand", ""
            return
        visit = actor.visits[0]
        if visit.peer != "boss":
            target = self._homes[visit.peer]
            person.direction = 1 if target.x > target.lane else -1
            host = self._actors[visit.peer].person
            if (host.x, host.y) != (target.x, target.y):
                person.pose, person.text = "stand", ""
                return
        person.pose = "talk"
        person.reporting = visit.peer == "boss"
        person.text = visit.text or (tr("已完成") if visit.final else tr("发送协作消息"))
        # During a popup, a zoom away, or contention for a bubble slot,
        # only the employee whose words reached the screen consumes time.
        if self.presented is None or (person.key, person.text) in self.presented:
            actor.hold += dt
        # Accelerate travel first. Preserve at least one readable phase
        # per visit regardless of batch size or a stalled event loop.
        if not visit.duration:
            size = len(person.text)
            pace = 1. + min(1.35, .13 * max(0, plan.pending - 1)) + (.27 if actor.brisk else 0.)
            # A long queue can speed up travel and short acknowledgements.
            # Freeze the reading budget at the start of this visit so a new
            # batch cannot jump a speaker ahead by several pages.
            minimum = max(1.15, min(12., .65 + size * .055)) if visit.text else .85
            visit.duration = max(minimum, min(4.5, 1.45 + size * .055) / pace)
        person.progress = min(1., actor.hold / visit.duration)
        if actor.hold >= visit.duration:
            actor.visits.pop(0)
            actor.hold = 0.
            if visit.next_seat_time:
                actor.seat_time = visit.next_seat_time
                home.busy = home.online and actor.worker.status in ("running", "done")
            if visit.peer == "boss":
                self._queue.pop(0)
                return "reported"

    def _advance(self, dt):
        self.people[0].text = ""
        self._gap = max(0., self._gap - dt)
        plan = self._schedule()
        speed = min(4., 1.45 + .36 * plan.pending + (.65 if not self._snapshot.busy else 0))
        retired = []
        reported = False
        for key, actor in self._actors.items():
            action = self._move(actor, plan, dt, speed)
            if action == "reported":
                reported = True
            elif action == "exit":
                retired.append(key)
        _pass_in_aisle(self._actors.values(), dt)
        for key, visit in plan.hosts.items():
            guest = self._actors[visit.key].person
            if guest.pose == "talk":
                # Pause typing and turn to listen. Keep the same chair and
                # avoid echoing an identical activity bubble over both heads.
                host = self._actors[key].person
                host.pose = "idle"
                host.direction = 1 if guest.x > host.x else -1
                if host.text == guest.text:
                    host.text = ""
        if reported:
            # A long line already has people standing by. Their 97-unit
            # approach to the corner leaves the previous speaker enough
            # time to clear its 66-unit exit leg. Start both walks together
            # on the next frame, without shortening either reading time.
            self._gap = .03 if len(self._queue) > 8 else .12 if len(self._queue) > 4 else .28
        if retired:
            for key in retired:
                del self._actors[key]
            self._arrange()

    def step(self, t):
        # A sleeping window or a delayed event loop must not skip a scene.
        dt = min(.12, max(0., t - self._last))
        self._last = t
        if any(a.walk or a.visits or a.leaving or a.seat_time or a.person.pose == "talk"
               for a in self._actors.values()):
            self._advance(dt)
            return True


class Engine:
    """Project the same simulation onto the available office floor."""

    WIDTH, HEIGHT, GUTTER = 752, 480, 32

    def __init__(self):
        self._stage = _Stage()
        self._room = (self.WIDTH, self.HEIGHT, self.GUTTER)
        self.zones, self.desks, self.people = [], [], []

    def fit(self, room):
        if self._room != room:
            self._room = room
            self._project()

    def sync(self, snapshot: Snapshot, t, *, animate=True, arrivals=None):
        if self._stage.sync(snapshot, t, animate=animate, arrivals=arrivals) or arrivals is not None:
            self._project()

    def arrivals(self):
        stage = self._stage
        return Arrivals(
            frozenset((w.turn, w.key) for w in stage._snapshot.workers),
            frozenset((job.turn, key) for key, job in stage._finished.items()),
            frozenset((v.turn, v.key, v.peer) for a in stage._actors.values() for v in a.visits),
            stage._snapshot.withdrawals,
        )

    def step(self, t):
        if self._stage.step(t):
            self._project()

    def presented(self, visible):
        self._stage.presented = visible

    def _project(self):
        width, height, gutter = self._room
        sx = (width - gutter) / (self.WIDTH - self.GUTTER)

        def x(value):
            return gutter + value * sx

        def y(value):
            # Distribute spare height between the device row and the
            # cross aisle. Keep the boss and visitors next to the composer.
            fraction = min(1., max(0., (value - 66) / (318 - 66)))
            return value + self.HEIGHT - 428 + fraction * (height - self.HEIGHT)

        self.zones = [replace(z, x=x(z.x), w=z.w * sx) for z in self._stage.zones]
        self.desks = [replace(d, x=x(d.x), y=y(d.y), lane=x(d.lane))
                      for d in self._stage.desks]
        # Use one position for the body, label, bubble and click target.
        # The unprojected positions continue to time the original routes.
        self.people = [replace(p, x=x(p.x), y=y(p.y) + p.sidestep) for p in self._stage.people]
