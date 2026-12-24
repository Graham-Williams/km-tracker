/*
 * Guided cup finish: photo → one screen per player → review.
 *
 * Progressive enhancement over the plain form in cup_session_complete.html.
 * All state lives in `S`; the steps are drawn from it, and syncForm() copies it
 * into the form's own fields right before the submit, so the POST contract is
 * the plain form's. If this file fails to load or start() throws, the plain
 * form is what the page shows.
 *
 * Rules worth knowing before changing anything here:
 *   - A scoreboard ROW (its index in the read) is the identity, never the
 *     character name: Miis, custom names and Switch duplicates all repeat.
 *   - Names and characters are untrusted text. textContent only, never HTML.
 *   - guessRows() is the only thing that pre-selects, and it only ever touches
 *     players nobody has settled yet.
 *   - Nothing is submitted for the user, and nothing they see is a claim that
 *     the photo is right: every score stays editable.
 *   - The whole draft is kept in sessionStorage, because the server answers a
 *     rejected submit with a redirect and a locked phone may reload the page.
 *
 * Needs downscalePhoto() from photo_score.js.
 */
(function () {
    "use strict";

    var DRAFT_PREFIX = "km-finish-";
    var DRAFT_VERSION = 1;
    var SETTLE_MS = 350;
    // Nobody should be stuck behind a photo on bad signal.
    // The read limit leaves the server room to give up first and say why
    // (extraction.EXTRACTION_TIMEOUT_S).
    var DECODE_TIMEOUT_MS = 20000, SAVE_TIMEOUT_MS = 60000, READ_TIMEOUT_MS = 35000;
    var TYPED_MSG = "Typed in. Or tap their row.";
    var gaveUp = false;  // showPlainForm() was called
    var DECODE_ERROR_MSG =
        "Couldn’t read that image. Try taking the photo with the camera, or use a JPEG or PNG.";

    // ---- Pure helpers -----------------------------------------------------

    function norm(character) {
        return String(character == null ? "" : character).trim().toLowerCase();
    }

    /*
     * Which row to pre-select for each player on ONE scoreboard.
     *
     * rows:    [{character, is_highlighted}] as read from the photo.
     * players: [{likely, row, settled}] in roster order. `settled` = confirmed
     *          or picked by hand; `row` is the row they hold (null if typed).
     * Returns one entry per player: null for a settled one (never touched),
     * else {row: index|null, sure: bool, reason}. Reasons are app.py's
     * PRESELECT_REASONS.
     *
     *   1. Exactly one free row wears the player's likely character, and no
     *      other undecided player has the same one. If the photo highlights any
     *      row (Wii marks the humans), only highlighted rows count.
     *   2. Two or more look-alike rows free: no pre-selection. It would be a
     *      gamble, and a wrong one is easy to tap straight past.
     *   3. As many highlighted rows as players, one undecided player and one
     *      highlighted row left: it's theirs.
     *   4. Otherwise nothing.
     */
    function guessRows(rows, players) {
        var taken = {};
        players.forEach(function (p) {
            if (p.settled && p.row !== null) taken[p.row] = true;
        });
        var highlighted = [];
        rows.forEach(function (r, i) { if (r.is_highlighted) highlighted.push(i); });
        function none(reason) { return { row: null, sure: false, reason: reason }; }

        var out = players.map(function (p, n) {
            if (p.settled) return null;
            var likely = norm(p.likely);
            if (!likely) return none("no_recent_character");
            var shared = players.some(function (o, m) {
                return m !== n && !o.settled && norm(o.likely) === likely;
            });
            if (shared) return none("shared_character");
            var wearing = [];
            rows.forEach(function (r, i) { if (norm(r.character) === likely) wearing.push(i); });
            var free = wearing.filter(function (i) {
                return !taken[i] && (!highlighted.length || rows[i].is_highlighted);
            });
            if (free.length !== 1) return none(free.length ? "look_alike_rows" : "not_on_screen");
            return { row: free[0], sure: wearing.length === 1, reason: "likely_character" };
        });

        if (highlighted.length === players.length) {
            var undecided = out.filter(function (g) { return g && g.row === null; });
            var left = highlighted.filter(function (i) {
                return !taken[i] && !out.some(function (g) { return g && g.row === i; });
            });
            if (undecided.length === 1 && left.length === 1) {
                undecided[0].row = left[0];
                undecided[0].reason = "last_one_left";
            }
        }
        return out;
    }

    /*
     * Places from final scores, the way the rest of the app shows them:
     * entries: [{id, total}], winners: tiebreaker winners' ids. Returns the
     * entries best first with `place` ("1st", "T-3rd") added.
     */
    function placesFor(entries, winners) {
        function won(e) { return winners.indexOf(e.id) !== -1; }
        var sorted = entries.map(function (e, i) {
            return { id: e.id, total: e.total, order: i };
        }).sort(function (a, b) {
            return b.total - a.total || won(b) - won(a) || a.order - b.order;
        });
        sorted.forEach(function (e, i) {
            var prev = sorted[i - 1];
            e.rank = prev && prev.total === e.total && won(prev) === won(e) ? prev.rank : i + 1;
        });
        sorted.forEach(function (e) {
            var count = sorted.filter(function (o) { return o.rank === e.rank; }).length;
            e.place = (count > 1 ? "T-" : "") + ordinal(e.rank + count - 1);
        });
        return sorted;
    }

    function ordinal(n) {
        var s = ["th", "st", "nd", "rd"], v = n % 100;
        return n + (s[(v - 20) % 10] || s[v] || s[0]);
    }
    function signed(n) { return n > 0 ? "+" + n : n < 0 ? "−" + -n : "0"; }
    function joinNames(names) {
        if (names.length < 2) return names.join("");
        return names.slice(0, -1).join(", ") + " and " + names[names.length - 1];
    }
    // The whole number the SERVER would accept, or null. Not parseInt: it would
    // read "1e3" as 1 and show a confident total for input the server rejects.
    function wholeNumber(raw) {
        raw = String(raw).trim();
        return /^-?\d{1,9}$/.test(raw) ? parseInt(raw, 10) : null;
    }

    function $(id) { return document.getElementById(id); }
    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text != null) node.textContent = text;
        return node;
    }
    function button(className, text) {
        var node = el("button", className, text);
        node.type = "button";
        return node;
    }

    // ---- The page ---------------------------------------------------------

    function start(cfg) {
        var form = $("cup-form");
        var S = freshState();
        var draftKey = DRAFT_PREFIX + cfg.cupId;
        var photoKey = draftKey + "-photo";
        // Bumped to abandon async work: a stale answer must never land.
        var photoSeq = 0;
        var readSeq = 0;
        var photoBusy = false;   // a photo is being shrunk or uploaded
        var photoRequest = null; // AbortController of the latest upload
        var reading = false;     // photos are being read
        var saving = false;
        var previews = {};       // console index -> data URL picked this visit
        var showAll = {};        // console index -> "See all characters" tapped
        var movedMsg = "";       // "Bob had that one, …"
        // A double tap must not also hit whatever just appeared under the
        // finger: the next step's button, or a scoreboard row. The whole form
        // is dead for a moment after a step change or a list that moved.
        var settling = null;

        function freshState() {
            var rows = Array.prototype.slice.call(form.querySelectorAll(".score-row"));
            return {
                step: "photo", i: 0, edit: false, undo: null,
                photo: null, photoLost: false, photoAt: cfg.consoles.length - 1,
                note: "",
                ties: [],  // [{key, winner}], see tieGroups()
                fields: {},
                consoles: cfg.consoles.map(function (c) {
                    // stale: the photo was replaced after `read` was made.
                    // unanswered: an upload was cut off, so it may still land.
                    return { saved: !!c.photoSaved, skipped: false, noRead: false, read: null,
                             stale: false, unanswered: false };
                }),
                players: rows.map(function (row) {
                    var line = row.querySelector(".line-input");
                    return {
                        id: parseInt(row.dataset.playerId, 10),
                        name: row.querySelector(".score-name").textContent.trim(),
                        hasLine: !!line, line: line ? line.defaultValue : "0", lineTouched: false,
                        done: false,
                        marks: cfg.consoles.map(function () { return freshMark(); })
                    };
                })
            };
        }
        // One player on one scoreboard: the row they hold and their score, plus
        // the last thing guessRows() said before a person settled it.
        // tapped: a person chose the row. mine: a person tapped or typed, so no
        // more guessing. released: the guessed row their typed score overruled.
        function freshMark() {
            return { row: null, score: "", sure: false, tapped: false, mine: false,
                     released: null, guess: null, reason: null };
        }

        // ---- Draft --------------------------------------------------------

        function store(key, value) {
            try {
                if (value === null) sessionStorage.removeItem(key);
                else sessionStorage.setItem(key, value);
                return true;
            } catch (e) { return false; }  // blocked or full: carry on without
        }
        function load(key) {
            try { return sessionStorage.getItem(key); } catch (e) { return null; }
        }
        function saveDraft() {
            var copy = {};
            Object.keys(S).forEach(function (k) { copy[k] = S[k]; });
            // The photo has its own key: it is big, and must not be what stops
            // the scores being kept.
            copy.photo = null;
            copy.hadPhoto = S.photo !== null;
            copy.v = DRAFT_VERSION;
            store(draftKey, JSON.stringify(copy));
        }
        function savePhotoDraft() {
            store(photoKey, null);
            if (S.photo) store(photoKey, S.photo);
        }
        function dropOldDrafts() {
            try {
                Object.keys(sessionStorage).forEach(function (key) {
                    if (key.indexOf(DRAFT_PREFIX) === 0 && key !== draftKey && key !== photoKey) {
                        sessionStorage.removeItem(key);
                    }
                });
            } catch (e) { /* storage unavailable */ }
        }

        function restoreDraft() {
            var raw = load(draftKey);
            if (!raw) return;
            var fresh = S;
            try {
                var d = JSON.parse(raw);
                if (d.v !== DRAFT_VERSION) return;
                S = mergeDraft(d);
            } catch (e) {
                S = fresh;  // a draft we can't use is worth less than a working page
            }
        }

        // Lay saved players' entries over fresh ones. Returns the saved by id.
        function mergePlayers(players, savedPlayers, consoles) {
            var saved = {};
            savedPlayers.forEach(function (p) { saved[p.id] = p; });
            players.forEach(function (p) {
                var dp = saved[p.id];
                if (!dp) return;
                if (p.hasLine && dp.lineTouched) { p.line = String(dp.line); p.lineTouched = true; }
                p.marks.forEach(function (m, k) {
                    var dm = dp.marks[k], read = consoles[k].read;
                    var valid = function (i) { return read && read.rows[i] ? i : null; };
                    m.score = String(dm.score);
                    m.row = valid(dm.row);
                    m.guess = valid(dm.guess);
                    m.reason = dm.reason;
                    m.released = valid(dm.released);
                    m.sure = !!dm.sure;
                    m.tapped = !!dm.tapped && m.row !== null;
                    m.mine = !!dm.mine;
                });
                p.done = !!dp.done && playerOk(p);
            });
            return saved;
        }

        // The server's page is the truth about who is playing, their names,
        // which lines apply and which photos exist; the draft is the truth
        // about what was entered.
        function mergeDraft(d) {
            var out = freshState();
            out.consoles.forEach(function (c, k) {
                var dc = d.consoles[k];
                c.skipped = !!dc.skipped;
                c.noRead = !!dc.noRead;
                c.stale = !!dc.stale;
                c.unanswered = !!dc.unanswered;
                if (dc.read && (cfg.mixed ? c.saved : true)) c.read = cleanRead(dc.read);
            });
            var saved = mergePlayers(out.players, d.players, out.consoles);
            out.ties = (d.ties || []).map(function (t) {
                return { key: String(t.key), winner: t.winner };
            });
            out.fields = d.fields || {};
            out.note = String(d.note || "");
            out.photo = cfg.mixed ? null : load(photoKey);
            out.photoLost = !cfg.mixed && !out.photo && !!(d.hadPhoto || d.photoLost);
            out.photoAt = d.photoAt in out.consoles ? d.photoAt : out.photoAt;
            out.step = d.step;

            var sameRoster = d.players.length === out.players.length &&
                out.players.every(function (p) { return saved[p.id]; });
            var at = out.players.findIndex(function (p) {
                return d.players[d.i] && p.id === d.players[d.i].id;
            });
            out.i = Math.max(at, 0);
            if (sameRoster) {
                out.edit = !!d.edit;
                out.undo = typeof d.undo === "string" ? d.undo : null;
            }
            if (out.step === "player" || out.step === "review") {
                // Someone joined, or a player's draft no longer holds up.
                var todo = out.players.findIndex(function (p) { return !p.done; });
                if (out.step === "review" && todo >= 0) {
                    out.step = "player";
                    out.i = todo;
                    out.edit = true;  // just the ones still to do, then back
                }
                if (out.step === "player" && at < 0) out.i = Math.max(todo, 0);
            }
            return out;
        }

        // ---- Reading rows -------------------------------------------------

        function cleanRead(read) {
            return {
                id: typeof read.id === "number" ? read.id : null,
                likely: read.likely || {},
                rows: read.rows.map(function (r) {
                    return {
                        position: r.position, character: String(r.character == null ? "" : r.character),
                        points: r.points, is_highlighted: !!r.is_highlighted
                    };
                })
            };
        }

        function guess(k) {
            var read = S.consoles[k].read;
            if (!read) return;
            guessRows(read.rows, S.players.map(function (p) {
                return { likely: read.likely[p.id], row: p.marks[k].row, settled: confirmed(p) || p.marks[k].mine };
            })).forEach(function (g, n) {
                if (!g) return;
                var m = S.players[n].marks[k];
                m.row = m.guess = g.row;
                m.sure = g.sure;
                m.reason = g.reason;
                m.released = null;
                m.score = g.row === null ? "" : String(read.rows[g.row].points);
            });
        }
        function guessAll() { S.consoles.forEach(function (_, k) { guess(k); }); }

        // Take `row` for player n. If a later player held it, they lose it and
        // have to be checked again. False if there was nothing to do.
        function pick(n, k, row) {
            var p = S.players[n], m = p.marks[k], had = scoreOf(m);
            if (m.row === row && m.tapped && had !== null) return false;
            movedMsg = "";
            if (m.row !== row) {
                S.players.forEach(function (q, j) {
                    if (j === n || q.marks[k].row !== row) return;
                    if (q.done && S.edit) {
                        movedMsg = q.name + " had that one, so you’ll check " + q.name + " next.";
                    }
                    q.done = false;
                    q.marks[k].mine = q.marks[k].tapped = false;
                });
            }
            // Choosing the row they already have, or had until they corrected
            // its score, keeps the correction.
            if (had === null || (m.row !== row && m.released !== row)) {
                m.score = String(S.consoles[k].read.rows[row].points);
            }
            m.row = row;
            m.released = null;
            m.mine = m.tapped = true;
            guess(k);
            return true;
        }

        // A new photo makes everything taken from the old one meaningless.
        // Scores typed without a row stay, and stay confirmed.
        function forgetRead(k) {
            S.consoles[k].read = null;
            S.consoles[k].stale = false;
            S.players.forEach(function (p) {
                if (p.marks[k].row !== null) {
                    p.marks[k] = freshMark();
                    p.done = false;
                }
                p.marks[k].guess = p.marks[k].reason = p.marks[k].released = null;
            });
            S.edit = false;
            S.undo = null;
        }

        // ---- Scores -------------------------------------------------------

        function scoreOf(m) {
            var v = wholeNumber(m.score);
            return v === null || v < 0 ? null : v;
        }
        function lineOf(p) {
            if (!p.hasLine || String(p.line).trim() === "") return 0;
            var v = wholeNumber(p.line);
            return v === null || Math.abs(v) > cfg.maxLine ? null : v;
        }
        // Raw cup score (a mixed cup's halves added up), or null.
        function rawOf(p) {
            return p.marks.reduce(function (sum, m) {
                var v = scoreOf(m);
                return sum === null || v === null ? null : sum + v;
            }, 0);
        }
        function totalOf(p) {
            var raw = rawOf(p), line = lineOf(p);
            return raw === null || line === null ? null : raw + line;
        }
        function playerOk(p) { return totalOf(p) !== null; }
        // Done, and still fit to save: clearing a score undoes the confirming.
        function confirmed(p) { return p.done && playerOk(p); }

        // A score typed over a GUESSED row says the guess was wrong: let the
        // row go, so it is neither locked for the others nor recorded. Over a
        // row the person TAPPED it says the photo's digits were misread: keep
        // it. Only once the score is finished (change, Next, Back), not on
        // every keystroke. Typing the released row's points again undoes it, if
        // nobody has settled on that row since.
        function commitScores(p) {
            var changed = false;
            p.marks.forEach(function (m, k) {
                var read = S.consoles[k].read, v = scoreOf(m), was = m.released;
                if (m.row === null && was !== null && v === read.rows[was].points &&
                    !S.players.some(function (q) {
                        return q !== p && q.marks[k].row === was && (q.marks[k].mine || confirmed(q));
                    })) {
                    m.row = was;
                    m.released = null;
                    changed = true;
                    return;
                }
                if (m.row === null || !read || m.tapped || v === null || v === read.rows[m.row].points) return;
                m.released = m.row;
                m.row = null;
                m.mine = true;
                changed = true;
            });
            if (changed) guessAll();
        }

        // The ties as they stand, highest first: {total, players (in roster
        // order, always), key, winner}. An answer in S.ties belongs to one
        // exact tie, named by its key: these players on this total. If a score,
        // a line or the roster changes either, the question is a new one.
        function tieGroups() {
            var byTotal = {}, groups = [];
            S.players.forEach(function (p) {
                var t = totalOf(p);
                if (t === null) return;
                if (!byTotal[t]) groups.push(byTotal[t] = { total: t, players: [] });
                byTotal[t].players.push(p);
            });
            groups = groups.filter(function (g) { return g.players.length > 1; });
            groups.forEach(function (g) {
                g.key = g.players.map(function (p) { return p.id; }).sort().join() + "=" + g.total;
                var answer = S.ties.find(function (t) { return t.key === g.key; });
                g.winner = answer ? answer.winner : undefined;
            });
            return groups.sort(function (a, b) { return b.total - a.total; });
        }
        function winners(groups) {
            return groups.map(function (g) { return g.winner; })
                .filter(function (id) { return id !== undefined; });
        }

        // ---- Moving between steps -----------------------------------------

        var STEPS = ["photo", "reading", "player", "review"];

        function go(step, i) {
            settle();
            S.step = step;
            if (i !== undefined) S.i = i;
            showAll = {};
            movedMsg = "";
            draw();
            window.scrollTo(0, 0);
            // With no list to choose from, the score is the only thing to do.
            var score = step === "player" &&
                !S.consoles.some(function (c) { return c.read; }) && $("finish-score-0");
            if (score) score.focus();
            else $({ photo: "photo-title", reading: "reading-title", player: "player-name", review: "review-title" }[step])
                .focus({ preventScroll: true });
        }

        function settle() {
            clearTimeout(settling);
            settling = setTimeout(function () {
                settling = null;
                form.classList.remove("is-settling");
                syncMain();
            }, SETTLE_MS);
            form.classList.add("is-settling");
        }

        function draw() {
            STEPS.forEach(function (name) { $("step-" + name).hidden = name !== S.step; });
            var back = S.step !== "photo" || previousPhoto() !== null || nextUnchecked(-1) < 0;
            $("finish-back").hidden = !back;
            $("finish-home").hidden = back;
            drawDots();
            ({ photo: drawPhoto, reading: drawReading, player: drawPlayer, review: drawReview })[S.step]();
            syncMain();
            saveDraft();
        }

        // The main button of the player and review steps.
        function syncMain() {
            [["player-next", S.step !== "player" || playerOk(S.players[S.i])],
             ["save-cup-btn", !saving]].forEach(function (pair) {
                var b = $(pair[0]), ready = pair[1];
                b.disabled = !ready || !!settling;
                b.classList.toggle("is-settling", ready && !!settling);  // no flicker
            });
        }

        function drawDots() {
            var dots = $("finish-dots"), total = S.players.length + 2;
            var on = S.step === "player" ? S.i + 2 : S.step === "review" ? total : 1;
            dots.textContent = "";
            for (var n = 0; n < total; n++) dots.appendChild(el("i", n < on ? "on" : ""));
        }

        function nextUnchecked(skip) {
            return S.players.findIndex(function (p, j) { return j !== skip && !confirmed(p); });
        }
        function toPlayers() {
            var todo = nextUnchecked(-1);
            if (todo < 0) go("review"); else go("player", todo);
        }

        function next() {
            var p = S.players[S.i];
            if (settling || !playerOk(p)) return;
            commitScores(p);
            p.done = true;
            guessAll();
            S.note = "";
            if (!S.edit && S.i < S.players.length - 1) return go("player", S.i + 1);
            var todo = nextUnchecked(-1);
            S.edit = todo >= 0;
            if (todo >= 0) return go("player", todo);
            S.undo = null;
            go("review");
        }

        function back() {
            if (S.step === "player") commitScores(S.players[S.i]);
            if (S.step === "reading") {
                stopReading();
                return go("photo");
            }
            if (S.step === "photo") {
                abandonPhoto();
                photoError("");
                if (nextUnchecked(-1) < 0) return go("review");
                S.photoAt = previousPhoto();
                return go("photo");
            }
            if (S.step === "review") return go("player", S.players.length - 1);
            if (S.edit) {
                // Cancel the whole edit, including anyone it knocked loose.
                S.edit = false;
                if (S.undo) {
                    // Merged like a draft: the page may have reloaded since,
                    // with another line or none.
                    var was = JSON.parse(S.undo), players = freshState().players;
                    mergePlayers(players, was, S.consoles);
                    S.players = players;
                    S.undo = null;
                    return toPlayers();
                }
            }
            if (S.i > 0) return go("player", S.i - 1);
            S.photoAt = photoOrder()[S.consoles.length - 1];
            go("photo");
        }

        function editPlayer(i) {
            S.note = "";
            S.undo = JSON.stringify(S.players);
            S.edit = true;
            go("player", i);
        }

        // ---- Photo --------------------------------------------------------

        // The console played last comes first: its results are the ones on
        // screen right now.
        function photoOrder() {
            return S.consoles.map(function (_, k) { return k; }).reverse();
        }
        function previousPhoto() {
            var order = photoOrder(), at = order.indexOf(S.photoAt);
            return at > 0 ? order[at - 1] : null;
        }
        function hasPhoto(k) { return cfg.mixed ? S.consoles[k].saved : S.photo !== null; }

        function drawPhoto() {
            var k = S.photoAt, c = cfg.consoles[k], have = hasPhoto(k);
            var first = k === photoOrder()[0];
            $("step-photo").classList.toggle("finish-has-photo", have);
            $("photo-title").textContent = have
                ? (cfg.mixed ? c.label + " photo" : "Your photo")
                : first ? "That’s the cup!" : "And the " + c.label + " screen?";
            $("photo-hint").textContent = have
                ? (cfg.mixed ? "Saved for " + c.races + "." : "It’ll be saved with the cup.")
                : first
                    ? "Grab the " + (cfg.mixed ? c.label + " " : "") + "results screen before it goes away."
                    : "The results from " + c.races + ", if you still have them.";
            $("photo-take-label").textContent = have ? "Take a new one" : "Take photo";
            $("photo-skip-btn").textContent = S.consoles[k].read
                ? "Skip, keep the scores I have" : cfg.mixed
                ? "Skip, I’ll type the " + c.label + " scores" : "Skip, I’ll type the scores";
            var keep = $("photo-keep-btn");
            keep.hidden = !have;
            keep.textContent = canRead(k) ? "Read this photo" : "Keep this photo";
            showImage($("photo-current"), have ? k : null);
            setPhotoBusy(photoBusy, photoBusy ? $("photo-progress").textContent : "");
        }

        function photoSrc(k) {
            if (previews[k]) return previews[k];
            return cfg.mixed ? cfg.consoles[k].photoUrl : "data:image/jpeg;base64," + S.photo;
        }
        function showImage(img, k) {
            img.hidden = k === null;
            if (k === null) { img.removeAttribute("src"); return; }
            img.src = photoSrc(k);
            img.alt = (cfg.mixed ? cfg.consoles[k].label + " results" : "Results") + " photo";
        }
        function setPhotoBusy(busy, text) {
            photoBusy = busy;
            $("photo-spinner").hidden = !busy;
            $("photo-progress").textContent = text || "";
            ["photo-take-btn", "photo-pick-btn", "photo-keep-btn"]
                .forEach(function (id) { $(id).disabled = busy; });
            // Skip and Back always work: a photo that hangs must not trap anyone.
            $("photo-skip-btn").hidden = !busy && hasPhoto(S.photoAt) && !canRead(S.photoAt);
        }
        function canRead(k) {
            var c = S.consoles[k];
            return !!cfg.extractUrl && hasPhoto(k) && (!c.read || c.stale);
        }
        // Forget the photo being worked on; whatever was there before stays.
        function abandonPhoto() {
            photoSeq++;
            if (photoRequest) photoRequest.abort();
            if (photoBusy) setPhotoBusy(false);
        }
        function photoError(msg) {
            $("photo-error").textContent = msg || "";
            $("photo-error").hidden = !msg;
        }

        function handleFile(file) {
            if (!file || photoBusy) return;
            var k = S.photoAt, seq = ++photoSeq;
            photoError("");
            setPhotoBusy(true, "Processing the photo…");
            var slow = setTimeout(function () {
                if (seq !== photoSeq) return;
                abandonPhoto();
                photoError(DECODE_ERROR_MSG);
            }, DECODE_TIMEOUT_MS);
            downscalePhoto(file, function (dataUrl) {
                clearTimeout(slow);
                if (seq !== photoSeq) return;
                if (!dataUrl) {
                    // Whatever photo was there before is still the one shown.
                    setPhotoBusy(false);
                    photoError(DECODE_ERROR_MSG);
                    return;
                }
                if (cfg.mixed) return upload(k, dataUrl, seq);
                S.photo = dataUrl.split(",")[1];
                S.photoLost = false;
                savePhotoDraft();
                photoReady(k, dataUrl);
            });
        }

        // A mixed cup's photos are saved one by one, straight away: two won't
        // fit in one request, and the server confirms each as it lands.
        // The server keeps the last one to arrive, and an earlier upload that
        // was cut off may have arrived after this one: then send this `again`.
        function upload(k, dataUrl, seq, again) {
            var c = cfg.consoles[k], s = S.consoles[k], earlier = s.unanswered;
            setPhotoBusy(true, "Saving the " + c.label + " photo…");
            s.unanswered = true;
            saveDraft();
            photoRequest = new AbortController();
            postJson(c.photoUrl, { image: dataUrl.split(",")[1], mime_type: "image/jpeg" },
                     SAVE_TIMEOUT_MS, "save the photo", photoRequest)
                .then(function (res) {
                    if (seq !== photoSeq) return;
                    // An error page from in between proves nothing either way.
                    s.unanswered = earlier || !(res.body.ok || res.body.error);
                    if (!res.ok || !res.body.ok) throw new Error(res.body.error || "");
                    s.saved = true;
                    if (earlier) {
                        s.unanswered = false;
                        return upload(k, dataUrl, seq, true);
                    }
                    photoReady(k, dataUrl);
                }).catch(function (e) {
                    if (seq !== photoSeq) return;
                    if (again) {
                        // The first copy is saved, so there is a photo to read.
                        s.unanswered = true;
                        return photoReady(k, dataUrl);
                    }
                    setPhotoBusy(false);
                    photoError((e.message || "Couldn’t save the photo.").replace(/\.?$/, ".") +
                        " Try again, or skip and type the scores.");
                });
        }

        // A replaced photo changes nothing that was entered until it has been
        // read: if it can't be, there is something to go back to.
        function photoReady(k, dataUrl) {
            var c = S.consoles[k];
            previews[k] = dataUrl;
            c.skipped = c.noRead = false;
            c.stale = c.read !== null;
            setPhotoBusy(false);
            afterPhoto();
        }

        // The next console that still wants a photo, then reading, then players.
        function afterPhoto() {
            photoError("");
            var order = photoOrder();
            var more = order.slice(order.indexOf(S.photoAt) + 1).filter(function (k) {
                return !hasPhoto(k) && !S.consoles[k].skipped;
            });
            if (more.length) { S.photoAt = more[0]; return go("photo"); }
            if (unread().length) return startReading();
            guessAll();
            toPlayers();
        }

        function skipPhoto() {
            abandonPhoto();
            var c = S.consoles[S.photoAt];
            if (hasPhoto(S.photoAt)) c.noRead = true; else c.skipped = true;
            afterPhoto();
        }
        function keepPhoto() {
            S.consoles[S.photoAt].noRead = false;
            afterPhoto();
        }

        // ---- Reading ------------------------------------------------------

        function unread() {
            return S.consoles.map(function (_, k) { return k; }).filter(function (k) {
                return canRead(k) && !S.consoles[k].noRead;
            });
        }

        function drawReading() {
            $("reading-text").textContent = "This takes a few seconds. " + (cfg.mixed
                ? "What you took is already saved." : "The photo will be saved with the cup.");
            var shots = $("reading-shots");
            shots.textContent = "";
            unread().forEach(function (k) {
                var img = el("img", "finish-shot");
                showImage(img, k);
                shots.appendChild(img);
            });
        }

        // One photo at a time: each read holds a server worker for seconds,
        // and there are only two.
        function startReading() {
            var todo = unread(), seq = ++readSeq, problems = [];
            var entered = todo.some(function (k) { return S.consoles[k].read; }) || nextUnchecked(-1) < 0;
            reading = true;
            S.note = "";
            go("reading");
            (function readNext() {
                if (!todo.length) return finish();
                var k = todo.shift();
                readPhoto(k).then(function (read) {
                    if (seq !== readSeq) return;
                    forgetRead(k);
                    S.consoles[k].read = read;
                }, function (e) {
                    if (seq !== readSeq) return;
                    S.consoles[k].noRead = true;
                    problems.push((cfg.mixed ? cfg.consoles[k].label + ": " : "") + e.message);
                }).then(function () { if (seq === readSeq) readNext(); });
            })();
            function finish() {
                reading = false;
                if (problems.length) {
                    S.note = problems.join(" ") +
                        (cfg.mixed ? " The photo is still saved" : " The photo will still be saved with the cup") +
                        (entered ? ", and everything you entered is unchanged." : ", so type the scores in.");
                }
                guessAll();
                toPlayers();
            }
        }
        function stopReading() {
            readSeq++;
            reading = false;
        }

        // Resolves to a clean read; rejects with a sentence worth showing.
        function readPhoto(k) {
            var payload = { cup_id: cfg.cupId };
            // On a mixed cup the server reads the copy it already saved.
            if (cfg.mixed) payload.block = cfg.consoles[k].block;
            else { payload.image = S.photo; payload.mime_type = "image/jpeg"; }
            return postJson(cfg.extractUrl, payload, READ_TIMEOUT_MS, "read the photo").then(function (res) {
                if (!res.ok) throw new Error(res.body.error || "Couldn’t read the photo.");
                var rows = res.body.raw_rows;
                if (!Array.isArray(rows) || !rows.length) {
                    throw new Error("Couldn’t find any scores in that photo.");
                }
                return cleanRead({ id: res.body.read_id, rows: rows, likely: res.body.likely_characters });
            });
        }

        // {ok, body}, or an Error with a sentence worth showing. `what` finishes
        // "Couldn't reach the server to …". abort: the caller's own
        // AbortController, if it may want to give up earlier.
        function postJson(url, payload, timeoutMs, what, abort) {
            var late = false;
            abort = abort || new AbortController();
            var timer = setTimeout(function () { late = true; abort.abort(); }, timeoutMs);
            return fetch(url, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
                signal: abort.signal
            }).then(function (res) {
                return res.json().catch(function () { return {}; }).then(function (body) {
                    return { ok: res.ok, body: body || {} };
                });
            }).catch(function () { return null; }).then(function (res) {
                clearTimeout(timer);
                if (late) throw new Error("The server took too long to " + what + ".");
                if (!res) throw new Error("Couldn’t reach the server to " + what + ".");
                return res;
            });
        }

        // ---- One player ---------------------------------------------------

        function drawPlayer() {
            var p = S.players[S.i];
            $("player-count").textContent = "Player " + (S.i + 1) + " of " + S.players.length;
            $("player-name").textContent = p.name;
            $("player-note").textContent = S.note;
            $("player-note").hidden = !S.note;
            var box = $("player-consoles");
            box.textContent = "";
            cfg.consoles.forEach(function (_, k) { box.appendChild(drawConsole(p, k)); });
            box.querySelectorAll("[data-why]").forEach(holdHeight);
            $("player-total-label").textContent = cfg.mixed ? "Total" : "Final with line";
            $("player-total-card").hidden = !cfg.mixed && !p.hasLine;

            var following = nextUnchecked(S.i);
            $("player-next").textContent =
                !S.edit && S.i < S.players.length - 1 ? "Next: " + S.players[S.i + 1].name
                : following >= 0 ? "Next: " + S.players[following].name
                : S.edit ? "Back to review" : "Review the cup";
            syncPlayer();
        }

        // Everything that follows a keystroke, without redrawing the inputs.
        function syncPlayer() {
            var p = S.players[S.i], total = totalOf(p);
            $("player-total").textContent = total === null ? "–" : String(total);
            syncMain();
            var msg = problem(p);
            $("player-problem").hidden = !msg;
            $("player-problem").textContent = msg;
            var entered = p.marks.filter(function (m) { return scoreOf(m) !== null; }).length;
            var half = !msg && entered > 0 && entered < p.marks.length;
            $("player-hint").hidden = !half;
            $("player-hint").textContent = half ? cfg.halfRowMsg : "";
            var line = $("finish-line");
            if (line) line.setAttribute("aria-invalid", String(lineOf(p) === null));
        }

        // What's wrong with something they entered, or "".
        function problem(p) {
            if (lineOf(p) === null) {
                return "Lines are whole numbers from −" + cfg.maxLine + " to +" + cfg.maxLine + ".";
            }
            if (p.marks.some(function (m) { return m.score.trim() !== "" && scoreOf(m) === null; })) {
                return "Scores are whole numbers, 0 or higher.";
            }
            return "";
        }

        function status(p, m) {
            if (m.row === null && m.mine) return ["calm", TYPED_MSG];
            if (m.row === null) return ["", "Which one is " + p.name + "? Tap their row."];
            if (m.tapped) return ["calm", "You picked this one."];
            if (confirmed(p)) return ["calm", "You confirmed this one."];
            if (m.sure) return ["calm", "Matched from the photo."];
            return ["", "Best guess from the photo. Is it right?"];
        }

        function showStatus(note, p, k) {
            var why = status(p, p.marks[k]);
            note.className = "finish-note " + why[0];
            note.textContent = why[1];
        }

        // Room for the longer of its two texts, so finishing a score never
        // moves the rows under a tap already on its way.
        function holdHeight(note) {
            var text = note.textContent, height = note.offsetHeight;
            note.textContent = TYPED_MSG;
            note.style.minHeight = Math.max(height, note.offsetHeight) + "px";
            note.textContent = text;
        }

        // After a finished score: the same rows, buttons and all, so the tap
        // that ended the typing still lands on what it was aimed at.
        function refreshConsoles(p) {
            $("player-consoles").querySelectorAll("[data-console]").forEach(function (box) {
                var k = +box.dataset.console, note = box.querySelector("[data-why]");
                if (note) showStatus(note, p, k);
                box.querySelectorAll("[data-row]").forEach(function (b) {
                    b.setAttribute("aria-pressed", String(p.marks[k].row === +b.dataset.row));
                });
            });
        }

        function drawConsole(p, k) {
            var c = cfg.consoles[k], read = S.consoles[k].read, m = p.marks[k];
            var box = el("section", "finish-console");
            box.dataset.console = k;
            if (cfg.mixed) {
                var head = el("h2", "finish-console-name", c.label + " ");
                head.id = "finish-console-" + k;
                head.appendChild(el("span", "", c.races));
                box.appendChild(head);
                box.setAttribute("aria-labelledby", head.id);
            }
            if (read) {
                var note = el("p");
                note.setAttribute("role", "status");
                note.dataset.why = "";
                showStatus(note, p, k);
                box.appendChild(note);
                drawRows(box, p, k);
                if (movedMsg) {
                    var moved = el("p", "finish-note", movedMsg);
                    moved.setAttribute("role", "status");
                    box.appendChild(moved);
                }
            }
            var nums = el("div", "finish-nums" + (p.hasLine ? " with-line" : ""));
            nums.appendChild(drawScore(p, k));
            if (p.hasLine) nums.appendChild(drawLine(p));
            box.appendChild(nums);
            return box;
        }

        function drawRows(box, p, k) {
            var rows = S.consoles[k].read.rows, m = p.marks[k];
            // Only EARLIER players block a row; a later one's is just a guess
            // or gets checked again.
            var holder = rows.map(function (_, i) {
                return S.players.find(function (q, j) { return j < S.i && q.marks[k].row === i; });
            });
            var anyHighlighted = rows.some(function (r) { return r.is_highlighted; });
            var likely = S.players.map(function (q) {
                return norm(S.consoles[k].read.likely[q.id]);
            }).filter(Boolean);
            var short = rows.map(function (r, i) { return i; }).filter(function (i) {
                return i === m.row || (anyHighlighted
                    ? rows[i].is_highlighted : likely.indexOf(norm(rows[i].character)) !== -1);
            });
            var all = showAll[k] || !short.some(function (i) { return !holder[i]; });
            var list = el("div", "finish-rows");
            (all ? rows.map(function (_, i) { return i; }) : short).forEach(function (i) {
                var r = rows[i], b = button("finish-pick");
                b.dataset.row = i;
                b.setAttribute("aria-pressed", String(m.row === i));
                b.disabled = !!holder[i];
                b.appendChild(el("span", "pos", r.position > 0 ? ordinal(r.position) : "–"));
                b.appendChild(el("span", "who", r.character || "(no name)"));
                if (holder[i]) b.appendChild(el("span", "holder", holder[i].name));
                b.appendChild(el("span", "pts", String(r.points)));
                b.addEventListener("click", function () {
                    var top = b.getBoundingClientRect().top;
                    if (!pick(S.i, k, i)) return;
                    var now = redrawInPlace('[data-console="' + k + '"] [data-row="' + i + '"]');
                    // Usually nothing moves, and a quick Next is meant.
                    if (Math.abs(now.getBoundingClientRect().top - top) > 1) {
                        settle();
                        syncMain();
                    }
                });
                list.appendChild(b);
            });
            box.appendChild(list);
            if (!all && short.length < rows.length) {
                var more = button("btn finish-second finish-all btn-secondary", "See all characters");
                more.addEventListener("click", function () {
                    showAll[k] = true;
                    settle();
                    redrawInPlace('[data-console="' + k + '"] .finish-pick:not(:disabled)');
                });
                box.appendChild(more);
            }
        }

        // Redraw this step without moving the page or losing keyboard focus.
        function redrawInPlace(focusSelector) {
            var y = window.scrollY;
            draw();
            var target = document.querySelector("#player-consoles " + focusSelector);
            if (target) target.focus({ preventScroll: true });
            window.scrollTo(0, y);
            return target;
        }

        function labelled(text, id) {
            var label = el("label", "lab", text);
            label.id = id + "-label";
            label.htmlFor = id;
            return label;
        }

        function drawScore(p, k) {
            var m = p.marks[k], id = "finish-score-" + k, box = el("div");
            box.appendChild(labelled(cfg.mixed ? cfg.consoles[k].label + " score" : "Score", id));
            var input = el("input", "finish-score");
            input.id = id;
            input.type = "number";
            input.inputMode = "numeric";
            input.min = "0";
            input.step = "1";
            input.placeholder = "–";
            input.value = m.score;
            input.setAttribute("aria-labelledby", "player-name " + id + "-label");
            input.addEventListener("input", function () {
                // A number field reports "" for text it can't use ("-").
                m.score = input.validity.badInput ? "-" : input.value;
                // Typing settles it, unless they've just cleared the box.
                m.mine = m.row !== null || m.score !== "";
                syncPlayer();
                saveDraft();
            });
            input.addEventListener("change", function () {
                if (S.players[S.i] !== p) return;
                commitScores(p);
                refreshConsoles(p);
                saveDraft();
            });
            box.appendChild(input);
            return box;
        }

        function lineWidth(p) {
            return Math.max(1, String(p.line).length) + 0.3 + "ch";
        }

        function drawLine(p) {
            var box = el("div");
            box.appendChild(labelled("Line", "finish-line"));
            var stepper = el("div", "finish-stepper");
            var value = el("label", "finish-line-value");
            var plus = el("span", "", "+");
            plus.setAttribute("aria-hidden", "true");
            var input = el("input");
            input.id = "finish-line";
            // No inputmode: iOS's numeric keypad has no minus key.
            input.type = "number";
            input.step = "1";
            input.setAttribute("aria-labelledby", "player-name finish-line-label");
            value.appendChild(plus);
            value.appendChild(input);

            function show() {
                plus.hidden = !(lineOf(p) > 0);
                input.style.width = lineWidth(p);
                syncPlayer();
                saveDraft();
            }
            function set(v) { p.line = String(v); p.lineTouched = true; show(); }
            input.value = p.line;
            input.addEventListener("input", function () {
                set(input.validity.badInput ? "-" : input.value);
            });
            input.addEventListener("blur", function () {
                if (lineOf(p) === 0) { p.line = "0"; input.value = "0"; show(); }
            });
            function stepBy(d, text, label) {
                var b = button("", text);
                b.setAttribute("aria-label", label);
                b.addEventListener("click", function () {
                    var v = (lineOf(p) || 0) + d;
                    set(Math.max(-cfg.maxLine, Math.min(cfg.maxLine, v)));
                    input.value = p.line;
                });
                return b;
            }
            stepper.appendChild(stepBy(-1, "−", "Lower the line"));
            stepper.appendChild(value);
            stepper.appendChild(stepBy(1, "+", "Raise the line"));
            box.appendChild(stepper);
            // Called before the box is on the page, so only the local parts.
            plus.hidden = !(lineOf(p) > 0);
            input.style.width = lineWidth(p);
            return box;
        }

        // ---- Review -------------------------------------------------------

        function drawReview() {
            var groups = tieGroups();
            // An answer is for one exact tie. That tie is gone, so is the answer.
            S.ties = S.ties.filter(function (t) {
                return groups.some(function (g) { return g.key === t.key; });
            });
            $("review-note").textContent = S.note;
            $("review-note").hidden = !S.note;
            var list = $("review-results");
            list.textContent = "";
            placesFor(S.players.map(function (p) {
                return { id: p.id, total: totalOf(p) };
            }), winners(groups)).forEach(function (e) {
                var i = S.players.findIndex(function (p) { return p.id === e.id; });
                var p = S.players[i], b = button("finish-result");
                b.dataset.edit = p.id;
                b.appendChild(el("span", "place", e.place));
                var name = el("span", "name", p.name);
                name.appendChild(el("small", "", detail(p)));
                b.appendChild(name);
                b.appendChild(el("span", "total", String(e.total)));
                b.appendChild(el("span", "edit", "Edit"));
                b.addEventListener("click", function () { editPlayer(i); });
                list.appendChild(b);
            });
            drawTies(groups);
            drawPhotoLine();
        }

        function detail(p) {
            function row(k) {
                var m = p.marks[k];
                return m.row === null ? null : S.consoles[k].read.rows[m.row];
            }
            if (cfg.mixed) {
                return cfg.consoles.map(function (c, k) {
                    var r = row(k);
                    return c.label + " " + scoreOf(p.marks[k]) + (r ? " (" + r.character + ")" : "");
                }).join(" + ");
            }
            var r = row(0);
            if (p.hasLine) {
                return (r ? r.character + ", " : "") + rawOf(p) + " with " + signed(lineOf(p)) + " line";
            }
            if (!r) return "Typed in";
            return r.character + (r.position > 0 ? ", " + ordinal(r.position) + " on screen" : "");
        }

        // One question per tie. The buttons keep roster order whatever is
        // chosen; only the results above re-sort.
        function drawTies(groups) {
            var box = $("review-ties");
            box.textContent = "";
            groups.forEach(function (g) {
                var note = el("div", "finish-note");
                note.setAttribute("role", "group");
                note.dataset.tie = g.total;
                note.appendChild(el("b", "", joinNames(g.players.map(function (p) { return p.name; })) +
                    " tied at " + g.total + "."));
                note.appendChild(document.createTextNode(" Who won the tiebreaker?"));
                var row = el("div", "finish-tie-buttons");
                function option(text, id) {
                    var b = button("", text);
                    b.dataset.winner = id === undefined ? "none" : id;
                    b.setAttribute("aria-pressed", String(g.winner === id));
                    b.addEventListener("click", function () {
                        S.ties = S.ties.filter(function (t) { return t.key !== g.key; });
                        if (id !== undefined) S.ties.push({ key: g.key, winner: id });
                        var y = window.scrollY;
                        draw();
                        box.querySelector('[data-tie="' + g.total + '"] [data-winner="' + b.dataset.winner + '"]')
                            .focus({ preventScroll: true });
                        window.scrollTo(0, y);
                    });
                    row.appendChild(b);
                }
                g.players.forEach(function (p) { option(p.name, p.id); });
                option("Leave tied");
                note.appendChild(row);
                box.appendChild(note);
            });
        }

        // Says outright whether each photo made it, so one can't go missing
        // unnoticed.
        function drawPhotoLine() {
            var box = $("review-photos");
            box.textContent = "";
            cfg.consoles.forEach(function (c, k) {
                var have = hasPhoto(k), name = c.label + " photo";
                var line = el("div", "finish-photo-line");
                line.appendChild(el("p", "", have
                    ? (cfg.mixed ? name + " saved ✓" : "The photo will be saved with the cup.")
                    : S.photoLost ? "The photo was lost when the page reloaded."
                    : S.consoles[k].unanswered ? "The " + name + " may not have been saved."
                    : "No " + (cfg.mixed ? name : "photo") + "."));
                var b = button("btn btn-secondary", have ? "Change photo" : "Add photo");
                b.dataset.photo = k;
                b.addEventListener("click", function () { S.note = ""; S.photoAt = k; go("photo"); });
                line.appendChild(b);
                box.appendChild(line);
            });
        }

        // ---- Saving -------------------------------------------------------

        function syncForm() {
            var matches = [], won = winners(tieGroups());
            S.players.forEach(function (p) {
                var row = form.querySelector('.score-row[data-player-id="' + p.id + '"]');
                row.querySelector(".score-input").value = rawOf(p);
                if (p.hasLine) row.querySelector(".line-input").value = lineOf(p);
                row.querySelector('[name="tiebreakers[]"]').checked = won.indexOf(p.id) !== -1;
                p.marks.forEach(function (m, k) {
                    var block = cfg.consoles[k].block, read = S.consoles[k].read;
                    if (cfg.mixed) {
                        row.querySelector('.block-score-input[data-block="' + block + '"]').value = scoreOf(m);
                    }
                    // No row but a released guess: only noted, as a wrong guess.
                    if (!read || read.id === null || (m.row === null && m.released === null)) return;
                    matches.push({
                        player_id: p.id, block: block, read_id: read.id, row_index: m.row,
                        preselected_row_index: m.guess, preselect_reason: m.reason
                    });
                });
            });
            $("photo-matches").value = JSON.stringify(matches);
            if (!cfg.mixed) {
                $("photo-data").value = S.photo || "";
                $("photo-mime").value = S.photo ? "image/jpeg" : "";
            }
        }

        function onSubmit(e) {
            if (gaveUp) return;  // the plain form speaks for itself
            // The buttons already keep people off the review step while any of
            // this is true; this is the backstop, since the server's rejection
            // is a full page round trip.
            if (saving || settling || S.step !== "review" || photoBusy || reading) {
                e.preventDefault();
                return;
            }
            var missing = S.players.filter(function (p) { return !confirmed(p); });
            if (missing.length) {
                e.preventDefault();
                missing.forEach(function (p) { p.done = false; });
                S.note = cfg.missingPrefix +
                    joinNames(missing.map(function (p) { return p.name; })) + ".";
                go("player", S.players.indexOf(missing[0]));
                return;
            }
            try {
                syncForm();
            } catch (err) {
                // Never send a half-filled form.
                e.preventDefault();
                if (window.console) console.error(err);
                S.note = "Something went wrong on this page, so nothing was sent. " +
                    "Reload it and save again; what you entered is kept.";
                draw();
                window.scrollTo(0, 0);
                return;
            }
            // One tap, one POST: the second would find the cup finished.
            saving = true;
            syncMain();
            $("save-cup-btn").textContent = "Saving…";
        }

        // ---- Courses, date, bets, notes -----------------------------------

        function detailFields() {
            return Array.prototype.slice.call($("finish-details").querySelectorAll("[name]"));
        }
        function restoreFields() {
            detailFields().forEach(function (f) {
                if (typeof S.fields[f.name] === "string") f.value = S.fields[f.name];
            });
        }

        // ---- Wiring -------------------------------------------------------

        dropOldDrafts();
        restoreDraft();
        restoreFields();

        [["photo-take-btn", "photo-take"], ["photo-pick-btn", "photo-pick"]].forEach(function (pair) {
            $(pair[0]).addEventListener("click", function () { $(pair[1]).click(); });
            $(pair[1]).addEventListener("change", function () {
                handleFile(this.files && this.files[0]);
                this.value = "";  // allow picking the same file again
            });
        });
        $("photo-keep-btn").addEventListener("click", keepPhoto);
        $("photo-skip-btn").addEventListener("click", skipPhoto);
        $("reading-type-btn").addEventListener("click", function () {
            stopReading();
            unread().forEach(function (k) { S.consoles[k].noRead = true; });
            guessAll();
            toPlayers();
        });
        $("player-next").addEventListener("click", next);
        $("finish-back").addEventListener("click", back);
        // Enter in a score box means Next, never "submit the cup".
        $("step-player").addEventListener("keydown", function (e) {
            if (e.key !== "Enter" || e.target.tagName !== "INPUT") return;
            e.preventDefault();
            next();
        });
        detailFields().forEach(function (f) {
            ["input", "change"].forEach(function (type) {
                f.addEventListener(type, function () { S.fields[f.name] = f.value; saveDraft(); });
            });
        });
        form.addEventListener("submit", onSubmit);
        form.addEventListener("click", function (e) {
            if (!settling) return;
            e.preventDefault();
            e.stopPropagation();
        }, true);
        // Back from History restores this page frozen mid-save; the server
        // knows whether the cup is finished.
        window.addEventListener("pageshow", function (e) { if (e.persisted) location.reload(); });

        // Hidden plain fields must not hold a submit up with a browser message
        // nobody can see; onSubmit and the server do the checking.
        form.noValidate = true;
        document.querySelector(".page").classList.add("guided");
        $("plain-header").hidden = true;
        $("plain-scores").hidden = true;
        $("finish-bar").hidden = false;
        $("finish-bar").insertBefore($("finish-home"), $("finish-bar").firstChild);
        $("review-guided").hidden = false;
        $("finish-details").open = false;

        guessAll();
        if (S.step === "reading") {
            if (unread().length) startReading(); else toPlayers();
        } else if (S.step === "photo" && !load(draftKey) && hasPhoto(S.photoAt)) {
            // Every photo is already in (saved at the swap and before): read them.
            afterPhoto();
        } else {
            draw();
        }
    }

    // Undo whatever start() managed before it threw.
    function showPlainForm() {
        gaveUp = true;
        document.querySelector(".page").classList.remove("guided");
        ["photo", "reading", "player"].forEach(function (s) { $("step-" + s).hidden = true; });
        ["finish-bar", "review-guided"].forEach(function (id) { $(id).hidden = true; });
        ["plain-header", "plain-scores", "step-review", "finish-home"].forEach(function (id) { $(id).hidden = false; });
        var page = document.querySelector(".page");
        page.insertBefore($("finish-home"), page.firstChild);
        $("finish-details").open = true;
    }

    window.CupFinish = {
        start: start, showPlainForm: showPlainForm,
        guessRows: guessRows, placesFor: placesFor
    };
})();
