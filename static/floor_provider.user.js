// LDIS Floor Sync — pulls who is on the floor, from FCLM, in your browser.
//
// The console's server has no Midway session and must never hold one, so
// every call below runs as you, from your machine, exactly as if you had
// opened the report yourself. What reaches the server is the finished
// snapshot: who was booked to which process in the last window, and
// where they were standing.
//
// Why Function Rollup rather than Employee Time Details: Time Details
// answers for one person per request, so a 30-person team is 30 requests
// and a site is hundreds. Function Rollup answers for a whole process at
// once, so the entire floor is one request per process — a dozen, for a
// site — and it already carries the name and the manager. Time Details
// stays the right tool for one person, and the console links to it.
//
// Station data is not in FCLM. It comes from the same places the
// network's "AAs Stations for Sites" script (@aakalish, @nirichm) reads
// them: Staffing Command Center, RoboScout and Inbound Flow. That part
// is best effort — if those calls are refused, presence and process
// still work and the console says stations are unavailable.
//
// ==UserScript==
// @name         LDIS Floor Sync
// @namespace    ldis
// @version      1.5.0-__LDIS_BUILD__
// @description  Sweeps FCLM for who is on the floor, and once a day reads yesterday's Function Rollup, Process Path Rollup and Employee Roster, and posts them to the L&D Operations Console.
// @match        __LDIS_MATCH__
// @grant        GM_xmlhttpRequest
// @connect      fclm-portal.amazon.com
// @connect      adapt-iad.amazon.com
// @connect      roboscout.amazon.com
// @connect      staffingcommandcenter-na.aka.amazon.com
// @connect      staffingcommandcenter-eu.aka.amazon.com
// @connect      inbound-flow-svc-iad-prod.amazon.com
// @updateURL    __LDIS_UPDATE__
// @downloadURL  __LDIS_UPDATE__
// ==/UserScript==

(function () {
    'use strict';

    var CONFIG_URL = '__LDIS_CONFIG__';
    var POST_URL = '__LDIS_POST__';
    var READER_VERSION = '1.5.0-__LDIS_BUILD__';
    var FCLM_PLAN_URL = '__LDIS_FCLM_PLAN__';
    var FCLM_DAY_URL = '__LDIS_FCLM_DAY__';
    var FCLM_ROSTER_URL = '__LDIS_FCLM_ROSTER__';
    var FCLM_WEEK_URL = '__LDIS_FCLM_WEEK__';
    var state = { running: false, lastRun: 0 };

    function log() {
        var args = ['[LDIS Floor]'].concat(Array.prototype.slice.call(arguments));
        console.log.apply(console, args);
    }

    function announce(detail) {
        document.dispatchEvent(new CustomEvent('ldis-floor-status', { detail: detail }));
    }

    /* ---------------------------------------------------------------
       FCLM: one Function Rollup per process, over an intraday window.
       --------------------------------------------------------------- */

    function pad(n) { return String(n).padStart(2, '0'); }

    function fclmDate(d) {
        return d.getFullYear() + '/' + pad(d.getMonth() + 1) + '/' + pad(d.getDate());
    }

    function rollupUrl(warehouseId, processId, from, to) {
        return 'https://fclm-portal.amazon.com/reports/functionRollup'
            + '?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&processId=' + encodeURIComponent(processId)
            + '&maxIntradayDays=1'
            + '&spanType=Intraday'
            + '&startDateIntraday=' + encodeURIComponent(fclmDate(from))
            + '&startHourIntraday=' + from.getHours()
            + '&startMinuteIntraday=' + from.getMinutes()
            + '&endDateIntraday=' + encodeURIComponent(fclmDate(to))
            + '&endHourIntraday=' + to.getHours()
            + '&endMinuteIntraday=' + to.getMinutes();
    }

    function fetchText(url, method, body, headers) {
        return new Promise(function (resolve, reject) {
            GM_xmlhttpRequest({
                method: method || 'GET',
                url: url,
                data: body,
                headers: headers,
                timeout: 60000,
                onload: function (r) { resolve(r.responseText); },
                onerror: function (e) { reject(e); },
                ontimeout: function () { reject(new Error('timeout: ' + url)); }
            });
        });
    }

    /* The report's header is two rows: the first names the columns, and
       any column it spans is named by the second. Walking both and
       expanding the spans gives a label -> index map that survives FCLM
       adding a column, which reading fixed positions would not. */
    function headerIndex(table) {
        var rows = table.querySelectorAll('thead tr');
        if (!rows.length) return null;
        var top = rows[0].children;
        /* Only the cells that actually carry a label: a report that
           spans its first columns down both rows and one that repeats
           them as empty cells then read the same. */
        var sub = rows.length > 1
            ? Array.prototype.slice.call(rows[1].children)
                .filter(function (c) { return (c.textContent || '').trim(); })
            : [];
        var map = {};
        var flat = 0;
        var subAt = 0;
        for (var i = 0; i < top.length; i++) {
            var cell = top[i];
            var span = parseInt(cell.getAttribute('colspan') || '1', 10) || 1;
            var label = (cell.textContent || '').trim();
            if (span === 1) {
                /* First occurrence wins. The attendance report repeats
                   In and Out for a second session, and keeping the last
                   one made the reader start at the second pair and see
                   only the people who had taken a break. */
                if (label && !(label.toLowerCase() in map)) map[label.toLowerCase()] = flat;
                flat += 1;
            } else {
                var group = label.toLowerCase();
                for (var s = 0; s < span; s++) {
                    var subLabel = subAt < sub.length ? (sub[subAt].textContent || '').trim() : '';
                    subAt += 1;
                    var key = (group + ' ' + subLabel).toLowerCase();
                    if (subLabel && !(key in map)) map[key] = flat;
                    flat += 1;
                }
            }
        }
        return map;
    }

    /* The header laid out as FCLM draws it: every cell placed on a grid,
       honouring both rowspan and colspan, and each column named by the
       labels stacked above it — "paid hours total", "nikestow each-total
       unit". headerIndex above reads two rows; the live Function Rollup
       has three (Paid Hours spans two rows over Small..Total; the units
       group spans one over EACH-Small.., which spans one over UNIT/UPH),
       and against the real report it named no column "paid hours total",
       so every person came back with no hours (found 27 Nov, against a
       saved SCN2 report; the old fixture had a two-row header). */
    function gridIndex(table) {
        var rows = table.querySelectorAll('thead tr');
        if (!rows.length) return null;
        var grid = [];
        for (var r = 0; r < rows.length; r++) {
            grid[r] = grid[r] || [];
            var col = 0;
            var cells = rows[r].children;
            for (var i = 0; i < cells.length; i++) {
                while (grid[r][col] !== undefined) col += 1;
                var rs = parseInt(cells[i].getAttribute('rowspan') || '1', 10) || 1;
                var cs = parseInt(cells[i].getAttribute('colspan') || '1', 10) || 1;
                /* Only the cell's own text: the caption-like filter
                   buttons FCLM nests in some headers are not labels. */
                var label = (cells[i].textContent || '').trim().replace(/\s+/g, ' ');
                for (var dr = 0; dr < rs; dr++) {
                    grid[r + dr] = grid[r + dr] || [];
                    for (var dc = 0; dc < cs; dc++) grid[r + dr][col + dc] = label;
                }
                col += cs;
            }
        }
        var width = 0;
        grid.forEach(function (row) { width = Math.max(width, row.length); });
        var map = {};
        for (var c = 0; c < width; c++) {
            var parts = [];
            for (var g = 0; g < grid.length; g++) {
                var lab = grid[g][c];
                if (lab && parts[parts.length - 1] !== lab) parts.push(lab);
            }
            var key = parts.join(' ').toLowerCase();
            if (key && !(key in map)) map[key] = c;
        }
        return map;
    }

    /* Units a person processed: the units column under the report's
       Total size band ("…each-total unit"), else any "total unit", else
       the jobs count — a process measured in jobs rather than units
       still says how much was done. */
    function unitsKey(map) {
        var keys = Object.keys(map);
        var pick = function (re) { for (var i = 0; i < keys.length; i++) if (re.test(keys[i])) return keys[i]; return null; };
        return pick(/-total unit$/) || pick(/total unit$/) || pick(/(^| )jobs$/);
    }

    /* The function a table reports on is in the heading above it, and
       the heading always carries FCLM's own id for it in brackets:
       "RF Pick [4300000184]". Anchoring on that rather than on "the
       nearest text before the table" is the difference between reading
       the function and reading whatever block happens to sit between
       them — the first version read the report's freshness stamp, so
       every row on the Staffing tab said the associate was working on
       "Data last checked at 2026-10-30 14:02 CET". */
    var FUNCTION_HEADING = /^\s*(.{2,80}?)\s*\[\s*\d{4,}\s*\]\s*$/;

    function functionNameFor(table) {
        /* The live report names each function in the table's own
           caption — "Stow Each Nike [4300034958]" — with filter buttons
           nested after it; the text before them is the name. */
        var caption = table.querySelector('caption');
        if (caption) {
            var own = '';
            for (var k = 0; k < caption.childNodes.length; k++) {
                if (caption.childNodes[k].nodeType === 3) own += caption.childNodes[k].nodeValue;
            }
            var hit = FUNCTION_HEADING.exec(own.trim().replace(/\s+/g, ' '));
            if (hit) return hit[1].trim();
        }
        var node = table;
        var hops = 0;
        while (node && hops < 40) {
            node = node.previousElementSibling || node.parentElement;
            if (!node || node.tagName === 'BODY' || node.tagName === 'HTML') break;
            hops += 1;
            /* Only the element's own text, so a wrapper containing the
               whole report does not match on something deep inside it. */
            var own = '';
            for (var i = 0; i < node.childNodes.length; i++) {
                if (node.childNodes[i].nodeType === 3) own += node.childNodes[i].nodeValue;
            }
            var text = (own || node.textContent || '').trim().replace(/\s+/g, ' ');
            var match = FUNCTION_HEADING.exec(text);
            if (match) return match[1].trim();
        }
        return null;
    }

    function parseRollup(html, process) {
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var tables = doc.querySelectorAll('table');
        var out = [];
        for (var t = 0; t < tables.length; t++) {
            var table = tables[t];
            var map = gridIndex(table);
            if (!map || !('id' in map) || !('name' in map)) continue;
            var fn = functionNameFor(table);
            /* The function's id, from the table ("function-4300034958") or
               its caption ("Stow Each Nike [4300034958]"). With the process
               path it is what the server's stream map is keyed on: a name
               alone can mean different work under different paths. */
            var fid = (/^function-(\d+)$/.exec(table.id || '') || [])[1]
                || (/\[(\d+)\]/.exec((table.querySelector('caption') || {}).textContent || '') || [])[1] || null;
            var unitsAt = unitsKey(map);
            var rows = table.querySelectorAll('tbody tr');
            for (var r = 0; r < rows.length; r++) {
                var cells = rows[r].children;
                if (!cells || cells.length <= map.name) continue;
                /* The table's own total row is marked by a spanning
                   first cell, which also shifts every index after it.
                   It is a sum, not a person. */
                if (parseInt(cells[0].getAttribute('colspan') || '1', 10) > 1) continue;
                var link = rows[r].querySelector('a[href*="employeeId="]');
                var employeeId = link
                    ? (link.getAttribute('href').split('employeeId=')[1] || '').split('&')[0]
                    : (cells[map.id].textContent || '').trim();
                var name = (cells[map.name].textContent || '').trim();
                /* The last row of each table is the table's own total,
                   which has no employee and must not become a person. */
                if (!employeeId || !name || /^total$/i.test(name)) continue;
                out.push({
                    employee_id: employeeId,
                    full_name: name,
                    manager_name: 'manager' in map && cells[map.manager]
                        ? (cells[map.manager].textContent || '').trim() : null,
                    station: 'station' in map && cells[map.station]
                        ? cleanStation((cells[map.station].textContent || '').trim()) : null,
                    process_key: process.key,
                    process_name: process.label,
                    function_name: fn,
                    function_id: fid,
                    paid_hours: numberAt(cells, map['paid hours total']),
                    units: unitsAt ? numberAt(cells, map[unitsAt]) : null,
                    unit_type: unitsAt ? unitsAt.replace(/ unit$/, '').split(' ').pop().replace(/-total$/, '').toUpperCase() : null
                });
            }
        }
        return out;
    }

    function cleanStation(value) {
        if (!value || value === '-' || value === '–') return null;
        return value;
    }

    function numberAt(cells, index) {
        if (index === undefined || !cells[index]) return null;
        var raw = (cells[index].textContent || '').trim().replace(/,/g, '');
        var n = parseFloat(raw);
        return isNaN(n) ? null : n;
    }

    /* ---------------------------------------------------------------
       Employee Time Details: one person per request, which is why it is
       not how the floor is swept. It is still the only place that says
       whether somebody is actually on the clock rather than merely
       booked to a process, so it runs as a second, bounded pass over
       the people a manager asked about — and it hands back the badge
       photo and the login in the same response, which the rollup cannot.
       --------------------------------------------------------------- */

    function timeDetailsUrl(warehouseId, employeeId, when) {
        return 'https://fclm-portal.amazon.com/employee/timeDetails'
            + '?employeeId=' + encodeURIComponent(employeeId)
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&spanType=Day'
            + '&startDateDay=' + encodeURIComponent(fclmDate(when));
    }

    /* FCLM writes session times as MM/DD-HH:MM:SS with no year. The year
       is the report's, and a session that runs past midnight is written
       against the next day, so the date carries. */
    function parseSessionTime(text, reference) {
        var m = /(\d{2})\/(\d{2})-(\d{2}):(\d{2}):(\d{2})/.exec(String(text || ''));
        if (!m) return null;
        var year = reference.getFullYear();
        var when = new Date(year, Number(m[1]) - 1, Number(m[2]),
                            Number(m[3]), Number(m[4]), Number(m[5]));
        /* A report run on 1 January showing 12/31 is last year's. */
        if (when - reference > 180 * 86400000) when.setFullYear(year - 1);
        if (reference - when > 180 * 86400000) when.setFullYear(year + 1);
        return when;
    }

    var FCLM_ORIGIN = 'https://fclm-portal.amazon.com';

    function absoluteUrl(src) {
        if (!src) return null;
        try {
            var url = new URL(src, FCLM_ORIGIN + '/employee/timeDetails');
            return url.protocol === 'https:' ? url.href : null;
        } catch (e) { return null; }
    }

    function infoField(doc, label) {
        var lines = doc.querySelectorAll('.employeeInfo .line, .employeeInfo span');
        for (var i = 0; i < lines.length; i++) {
            var tag = lines[i].querySelector ? lines[i].querySelector('.row-label') : null;
            if (!tag) continue;
            if ((tag.textContent || '').trim().toLowerCase() !== label) continue;
            var text = (lines[i].textContent || '').trim();
            return text.slice((tag.textContent || '').trim().length).trim();
        }
        return null;
    }

    /* FCLM writes a session as "Process<separator>Function", with its own
       glyph in the middle. Which glyph is not worth depending on, so
       anything that is not ordinary text is treated as the separator. */
    var TITLE_SEPARATOR = /[^\x20-\x7E]+/;

    function splitTaskTitle(title) {
        var parts = String(title || '').split(TITLE_SEPARATOR)
            .map(function (s) { return s.trim(); })
            .filter(Boolean);
        if (parts.length >= 2) return { process: parts[0], fn: parts.slice(1).join(' ') };
        return { process: parts[0] || null, fn: null };
    }

    /* Clock rows are the shift; breaks and time off task are states, not
       work. Telling them apart is the difference between "on Pick" and
       "punched in, off task", which is the whole question a manager has
       about somebody who is here but not on a process. */
    function taskKind(title) {
        if (/^onclock|^offclock/i.test(title)) return 'clock';
        if (/^break/i.test(title)) return 'break';
        if (/time off task|^tot\b/i.test(title)) return 'off-task';
        return 'work';
    }

    function parseTimeDetails(html, now) {
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var reference = now || new Date();
        /* FCLM writes the badge photo with whatever path it feels like,
           and a relative one is meaningless by the time it reaches the
           console — it was being dropped on arrival, which is why the
           table showed initials. Resolved against the page it came from,
           so what gets posted is an address that works from anywhere. */
        var photoEl = doc.querySelector('.employeeInfo img');
        var photo = photoEl ? absoluteUrl(photoEl.getAttribute('src')) : null;
        var out = {
            employee_login: infoField(doc, 'login'),
            employee_id: infoField(doc, 'empl id'),
            shift_code: infoField(doc, 'shift'),
            home_location: infoField(doc, 'location'),
            photo_url: photo,
            clock_state: 'unknown',
            clocked_in_at: null,
            clocked_out_at: null,
            current_title: null,
            current_process: null,
            current_function: null,
            current_kind: null,
            task_started_at: null
        };

        var rows = doc.querySelectorAll('table tbody tr');
        var onClock = [];
        var offClock = [];
        var activity = [];
        for (var r = 0; r < rows.length; r++) {
            var cells = rows[r].children;
            if (!cells || cells.length < 3) continue;
            var title = (cells[0].textContent || '').trim();
            var start = parseSessionTime(cells[1].textContent, reference);
            var end = parseSessionTime(cells[2].textContent, reference);
            if (!start) continue;
            var kind = taskKind(title);
            if (kind === 'clock') {
                if (!end) continue;
                if (/^onclock/i.test(title)) onClock.push({ start: start, end: end });
                else offClock.push({ start: start, end: end });
            } else {
                activity.push({ title: title, start: start, end: end, kind: kind });
            }
        }

        /* The row with no end is the one happening now. Failing that,
           the latest one that has started — a report refreshed a moment
           after a session closed has no open row at all. */
        var current = null;
        activity.forEach(function (row) {
            if (row.end) return;
            if (!current || row.start > current.start) current = row;
        });
        if (!current) {
            activity.forEach(function (row) {
                if (row.start > reference) return;
                if (!current || row.start > current.start) current = row;
            });
        }
        if (current) {
            var split = splitTaskTitle(current.title);
            out.current_title = current.title;
            out.current_process = split.process;
            out.current_function = split.fn;
            out.current_kind = current.kind;
            out.task_started_at = current.start.toISOString();
        }

        if (!onClock.length && !offClock.length) return out;

        /* A session that has not ended yet is written with an end at the
           next midnight, so "covers now" is what distinguishes somebody
           still on the clock from somebody whose shift is recorded and
           finished. */
        var covering = null;
        onClock.concat(offClock).forEach(function (session) {
            if (session.start <= reference && reference < session.end) {
                if (!covering || session.start > covering.start) covering = session;
            }
        });
        var latestOn = onClock.reduce(function (a, b) {
            return !a || b.start > a.start ? b : a;
        }, null);

        if (covering && onClock.indexOf(covering) > -1) {
            out.clock_state = 'in';
            out.clocked_in_at = covering.start.toISOString();
        } else if (covering) {
            out.clock_state = 'out';
            if (latestOn) out.clocked_out_at = latestOn.end.toISOString();
        } else if (latestOn && latestOn.end > reference) {
            out.clock_state = 'in';
            out.clocked_in_at = latestOn.start.toISOString();
        } else if (latestOn) {
            out.clock_state = 'out';
            out.clocked_out_at = latestOn.end.toISOString();
        }
        return out;
    }

    /* ---------------------------------------------------------------
       Stations. Not an FCLM report — the same three sources the
       network's stations script reads. Every one of them is optional.
       --------------------------------------------------------------- */

    function stationsFromSCC(warehouseId, region) {
        var base = 'https://staffingcommandcenter-' + region + '.aka.amazon.com/';
        return fetchText(base + 'getLatestGeneratedPlanRecord/' + warehouseId)
            .then(function (text) {
                var plan = JSON.parse(text);
                return fetchText(base + 'getPlanIntervals/' + plan.planId + '/' + warehouseId + '/Singles')
                    .then(function (intervalText) {
                        var intervals = JSON.parse(intervalText);
                        var now = new Date();
                        var chosen = null;
                        for (var i = 0; i < intervals.length; i++) {
                            if (intervals[i].startTime * 1000 <= now
                                && (!chosen || intervals[i].startTime > chosen.startTime)) {
                                chosen = intervals[i];
                            }
                        }
                        if (!chosen) return {};
                        return fetchText(
                            base + 'getStaffingPlansForWorkInterval/' + plan.planId + '/Singles',
                            'POST', JSON.stringify(chosen),
                            { 'Accept': '*/*', 'content-type': 'application/json' }
                        ).then(function (planText) {
                            var data = JSON.parse(planText);
                            var byId = {};
                            var map = data.employeeIdToStationsMap || {};
                            Object.keys(map).forEach(function (id) {
                                if (map[id] && map[id][0]) byId[id] = map[id][0].scannableId;
                            });
                            return byId;
                        });
                    });
            });
    }

    function stationsFromRoboScout(warehouseId) {
        var urls = [2078, 2080, 2081, 2079].map(function (instance) {
            return 'https://roboscout.amazon.com/view_plot_data/?sites=(' + warehouseId
                + ')&instance_id=' + instance
                + '&object_id=20672&BrowserTZ=America%2FNew_York&app_name=RoboScout';
        });
        return Promise.all(urls.map(function (url) {
            return fetchText(url).then(function (t) { return JSON.parse(t); })
                .catch(function () { return null; });
        })).then(function (results) {
            var byLogin = {};
            results.forEach(function (data) {
                if (!data || !data.data) return;
                var rows = {};
                data.data.forEach(function (point) {
                    if (['Station_Id', 'Associate Login', 'StationType', 'Floor'].indexOf(point.key) === -1) return;
                    var value = String(point.yValue);
                    if (value.indexOf('>') > -1) value = value.split('>')[1].split('<')[0];
                    rows[point.xValue] = rows[point.xValue] || {};
                    rows[point.xValue][point.key] = value;
                });
                Object.keys(rows).forEach(function (k) {
                    var row = rows[k];
                    if (!row['Associate Login']) return;
                    byLogin[String(row['Associate Login']).toLowerCase()] =
                        String(row.Floor || '').replace('paKiva', '')
                        + ' - ' + String(row.StationType || '').charAt(0) + (row.Station_Id || '');
                });
            });
            return byLogin;
        });
    }

    function attachStations(rows, warehouseId) {
        var byId = {};
        var byLogin = {};
        var attempts = [
            stationsFromSCC(warehouseId, 'eu').then(function (m) { Object.assign(byId, m); })
                .catch(function () { return stationsFromSCC(warehouseId, 'na')
                    .then(function (m) { Object.assign(byId, m); }).catch(function () {}); }),
            stationsFromRoboScout(warehouseId).then(function (m) { Object.assign(byLogin, m); })
                .catch(function () {})
        ];
        return Promise.all(attempts).then(function () {
            var attached = 0;
            rows.forEach(function (row) {
                var station = byId[row.employee_id]
                    || (row.employee_login ? byLogin[row.employee_login.toLowerCase()] : null);
                if (station && !row.station) { row.station = station; attached += 1; }
            });
            return attached;
        });
    }

    /* ---------------------------------------------------------------
       Employee ids to logins. The console knows people by login; FCLM
       reports them by id. Resolving here means the server never has to
       guess from a name.
       --------------------------------------------------------------- */

    var LOGIN_CACHE_KEY = 'ldisFloorLogins';

    function cachedLogins() {
        try { return JSON.parse(localStorage.getItem(LOGIN_CACHE_KEY) || '{}'); }
        catch (e) { return {}; }
    }

    function rememberLogins(map) {
        try {
            var merged = Object.assign(cachedLogins(), map);
            localStorage.setItem(LOGIN_CACHE_KEY, JSON.stringify(merged));
        } catch (e) { /* a full or blocked store is not a reason to fail the sweep */ }
    }

    function resolveLogins(rows) {
        var cache = cachedLogins();
        var unknown = [];
        rows.forEach(function (row) {
            if (cache[row.employee_id]) { row.employee_login = cache[row.employee_id]; }
            else if (unknown.indexOf(row.employee_id) === -1) { unknown.push(row.employee_id); }
        });
        if (!unknown.length) return Promise.resolve(0);

        var batches = [];
        for (var i = 0; i < unknown.length; i += 50) batches.push(unknown.slice(i, i + 50));
        var learned = {};
        return Promise.all(batches.map(function (batch) {
            var url = 'https://adapt-iad.amazon.com/api/employee-profile-svc/GetEmployeeProfiles'
                + '?employeeLogins=' + encodeURIComponent(JSON.stringify(batch));
            return fetchText(url).then(function (text) {
                var data = JSON.parse(text);
                Object.keys(data).forEach(function (key) {
                    var profile = data[key] || {};
                    if (profile.login) {
                        learned[String(profile.employeeId || key)] = profile.login;
                    }
                });
            }).catch(function () { /* no profile service, fall back to names */ });
        })).then(function () {
            rememberLogins(learned);
            rows.forEach(function (row) {
                if (!row.employee_login && learned[row.employee_id]) {
                    row.employee_login = learned[row.employee_id];
                }
            });
            return Object.keys(learned).length;
        });
    }

    /* ---------------------------------------------------------------
       PPA Employee Attendance: who is in the building, for the whole
       site, in one request.

       This is the right tool for "punched in or not" and the per-person
       Time Details pass is not — that one answers for one person at a
       time, so it only ever covered a manager's own team and only the
       people whose employee id was already known. This covers
       everybody, and it hands back the ids and names, which is how the
       people nobody could look up before become lookupable.
       --------------------------------------------------------------- */

    function attendanceUrl(warehouseId, when) {
        var next = new Date(when.getTime() + 86400000);
        return 'https://fclm-portal.amazon.com/reports/ppaAttendance'
            + '?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&spanType=Day'
            + '&startDateDay=' + encodeURIComponent(fclmDate(when))
            + '&maxIntradayDays=30'
            + '&startDateIntraday=' + encodeURIComponent(fclmDate(when))
            + '&startHourIntraday=0&startMinuteIntraday=0'
            + '&endDateIntraday=' + encodeURIComponent(fclmDate(next))
            + '&endHourIntraday=0&endMinuteIntraday=0';
    }

    function parseClockTime(text, day) {
        var m = /^\s*(\d{1,2}):(\d{2})/.exec(String(text || ''));
        if (!m) return null;
        var when = new Date(day.getTime());
        when.setHours(Number(m[1]), Number(m[2]), 0, 0);
        return when;
    }

    function parseAttendance(html, now) {
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var day = now || new Date();
        var out = [];
        var tables = doc.querySelectorAll('table');
        for (var t = 0; t < tables.length; t++) {
            var map = headerIndex(tables[t]);
            if (!map || !('employee id' in map) || !('employee name' in map)) continue;

            /* The In and Out columns repeat, and headerIndex keeps only
               the first of each name, so the pairs are read by position
               from where the first In sits. */
            var firstIn = map['in'];
            if (firstIn === undefined) continue;
            var rows = tables[t].querySelectorAll('tbody tr');
            for (var r = 0; r < rows.length; r++) {
                var cells = rows[r].children;
                if (!cells || cells.length <= firstIn) continue;
                var id = (cells[map['employee id']].textContent || '').trim();
                var name = (cells[map['employee name']].textContent || '').trim();
                if (!id || !name) continue;

                var lastIn = null;
                var lastOut = null;
                var open = false;
                for (var c = firstIn; c + 1 < cells.length; c += 2) {
                    var inAt = parseClockTime(cells[c].textContent, day);
                    var outAt = parseClockTime(cells[c + 1].textContent, day);
                    if (inAt) { lastIn = inAt; open = !outAt; }
                    if (outAt) { lastOut = outAt; if (!inAt || outAt > inAt) open = false; }
                }
                if (!lastIn && !lastOut) continue;

                out.push({
                    employee_id: id,
                    full_name: name,
                    manager_name: 'manager' in map && cells[map.manager]
                        ? (cells[map.manager].textContent || '').trim() : null,
                    shift_code: 'shift' in map && cells[map.shift]
                        ? (cells[map.shift].textContent || '').trim() : null,
                    clock_state: open ? 'in' : 'out',
                    clocked_in_at: open && lastIn ? lastIn.toISOString() : null,
                    clocked_out_at: !open && lastOut ? lastOut.toISOString() : null
                });
            }
            if (out.length) break;
        }
        return out;
    }

    /* Read and post are separate so the read can run beside the rollup
       sweep instead of after it: they are two independent reports and
       waiting for one to finish before asking for the other was costing
       the manager seconds for nothing. */
    function attendanceRead(config) {
        return fetchText(attendanceUrl(config.warehouse_id, new Date()))
            .then(function (html) { return parseAttendance(html, new Date()); });
    }

    function attendancePost(config, entries) {
        if (!entries || !entries.length) return Promise.resolve({ stored: 0, source: 'attendance' });
        return fetch(config.clock_url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ entries: entries, source: 'attendance' })
        }).then(function (r) { return r.json(); });
    }

    /* ---------------------------------------------------------------
       Badge photos. The console knows the addresses and puts them on the
       page; the browser usually just loads them. Usually — a photo is a
       cross-origin request to an FCLM endpoint behind Midway, and
       whether the session cookie rides along on a subresource is not
       something this console gets to decide.

       So the ones that did not load are fetched here instead, through
       the same channel every report comes down: as the signed-in user,
       from their own machine. The bytes become a blob URL in this tab
       and go nowhere else — the console never receives a photograph,
       only ever an address, which is the same rule as before.
       --------------------------------------------------------------- */

    var PHOTO_CONCURRENCY = 6;
    var photoCache = {};

    function fetchBlobUrl(url) {
        if (photoCache[url]) return Promise.resolve(photoCache[url]);
        return new Promise(function (resolve, reject) {
            GM_xmlhttpRequest({
                method: 'GET', url: url, responseType: 'blob',
                onload: function (r) {
                    var blob = r.response;
                    if (r.status >= 400 || !blob || !/^image\//.test(blob.type || '')) {
                        reject(new Error('not an image'));
                        return;
                    }
                    photoCache[url] = URL.createObjectURL(blob);
                    resolve(photoCache[url]);
                },
                onerror: function () { reject(new Error('photo request failed')); },
                ontimeout: function () { reject(new Error('photo timed out')); }
            });
        });
    }

    /* A photo that has not loaded yet is not a photo that failed, so an
       image still in flight is left alone and picked up by its own load
       handler. Only a decided failure — errored, or complete with
       nothing in it — is worth a second request. */
    function needsRepair(img) {
        if (!img.dataset.floorPhoto) return false;
        if (img.classList.contains('is-loaded')) return false;
        if (img.dataset.floorPhotoTried === '1') return false;
        return img.dataset.floorPhotoFailed === '1'
            || (img.complete && !img.naturalWidth);
    }

    function repairPhotos(scope) {
        var root = scope && scope.querySelectorAll ? scope : document;
        var broken = [];
        root.querySelectorAll('img[data-floor-photo]').forEach(function (img) {
            if (needsRepair(img)) broken.push(img);
        });
        if (!broken.length) return Promise.resolve(0);
        return runPooled(broken, PHOTO_CONCURRENCY, function (img) {
            img.dataset.floorPhotoTried = '1';
            return fetchBlobUrl(img.dataset.floorPhoto).then(function (blobUrl) {
                img.removeAttribute('data-floor-photo-failed');
                img.src = blobUrl;
                img.classList.add('is-loaded');
                return 1;
            });
        }).then(function (done) { return done.length; });
    }

    window.ldisFloorPhotos = function (scope) {
        return repairPhotos(scope).catch(function () { return 0; });
    };

    /* Images that are still loading when this runs get a second chance
       once they have settled, without the page having to ask again. */
    function watchPhotos() {
        document.addEventListener('error', function (e) {
            var img = e.target;
            if (img && img.tagName === 'IMG' && img.dataset
                && img.dataset.floorPhoto) {
                img.dataset.floorPhotoFailed = '1';
                repairPhotos(img.parentElement || document).catch(function () {});
            }
        }, true);
    }

    /* ---------------------------------------------------------------
       The task pass. One Employee Time Details request per person, so
       it is the expensive half of a sweep and is kept to the people it
       can actually tell us something new about: by the time it runs,
       attendance has said who is in the building and the rollup has
       said what most of them are doing, so what is left is whoever is
       punched in and unaccounted for. The console works out who that is
       (/floor/roster?only=needs_task) because it is the side that holds
       both halves.
       --------------------------------------------------------------- */

    var CLOCK_CONCURRENCY = 4;

    function runPooled(items, size, worker) {
        var index = 0;
        var results = [];
        function next() {
            if (index >= items.length) return Promise.resolve();
            var mine = index++;
            return Promise.resolve(worker(items[mine], mine))
                .then(function (value) { if (value) results.push(value); })
                .catch(function () { /* one person failing is not the pass failing */ })
                .then(next);
        }
        var runners = [];
        for (var i = 0; i < Math.min(size, items.length); i++) runners.push(next());
        return Promise.all(runners).then(function () { return results; });
    }

    function clockPass(config, scope) {
        var params = ['only=needs_task'];
        if (scope) params.push('am=' + encodeURIComponent(scope));
        var rosterUrl = config.roster_url + '?' + params.join('&');
        return fetch(rosterUrl, { credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                var roster = data.roster || [];
                if (!roster.length) return { stored: 0, asked: 0, narrowed: !!data.narrowed };
                announce({ phase: 'tasks', done: 0, total: roster.length });
                var done = 0;
                var now = new Date();
                return runPooled(roster, CLOCK_CONCURRENCY, function (person) {
                    return fetchText(timeDetailsUrl(config.warehouse_id, person.employee_id, now))
                        .then(function (html) {
                            var parsed = parseTimeDetails(html, new Date());
                            parsed.employee_login = parsed.employee_login || person.employee_login;
                            parsed.employee_id = parsed.employee_id || person.employee_id;
                            parsed.full_name = person.full_name;
                            return parsed;
                        })
                        .then(function (parsed) {
                            done += 1;
                            announce({ phase: 'tasks', done: done, total: roster.length });
                            return parsed;
                        });
                }).then(function (entries) {
                    if (!entries.length) return { stored: 0, asked: roster.length };
                    return fetch(config.clock_url, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ entries: entries })
                    }).then(function (r) { return r.json(); })
                      .then(function (result) {
                          result.asked = roster.length;
                          result.narrowed = !!data.narrowed;
                          return result;
                      });
                });
            });
    }

    /* ---------------------------------------------------------------
       The daily sync: yesterday's work, read from FCLM as you, posted to
       the console. Three reports, all already open to anyone who can see
       the site in FCLM:

         Function Rollup     units and paid hours per person, per
                             function, per process path — the associate
                             day, and summed, the process day.
         Process Path Rollup the planned rate for every line item, and
                             which process paths feed it.
         Employee Roster     who is employed, on which shift pattern.

       The console decides which days are due and the window each day
       covers (one operating day, from the early shift's usual start to
       the same time next morning, so a night belongs to the day it
       began); this script only reads and posts. It runs at most every
       thirty minutes from any console page, and a day is posted whole or
       not at all, so closing the tab half-way loses nothing but time.
       --------------------------------------------------------------- */

    function ownText(node) {
        var text = '';
        for (var i = 0; node && i < node.childNodes.length; i++) {
            if (node.childNodes[i].nodeType === 3) text += node.childNodes[i].nodeValue;
        }
        return text.trim().replace(/\s+/g, ' ');
    }

    function pprNumber(row, cls) {
        var cell = row.querySelector('td.' + cls);
        if (!cell) return null;
        var shown = cell.querySelector('.original') || cell;
        var raw = (shown.textContent || '').trim().replace(/,/g, '').replace(/%$/, '');
        var n = parseFloat(raw);
        return isNaN(n) ? null : n;
    }

    /* The PPR's "Hrs" columns carry class names ending in Seconds but
       show hours: 1,396 units in 7 hours is the 199.33 the report prints
       as the rate. Each line item names the process paths behind it in
       its popup — firePopup('Each-Receive#Receive Dock#…', '1003027#1003010#…')
       — which is what lets the console match a planned rate to the
       processes it holds without anyone typing a mapping. */
    function parsePPR(html) {
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var out = [];
        var tables = doc.querySelectorAll('table.ppr');
        for (var t = 0; t < tables.length; t++) {
            var main = null, core = null;
            var rows = tables[t].querySelectorAll('tr.lineItem');
            for (var r = 0; r < rows.length; r++) {
                var row = rows[r];
                var m = row.querySelector('td.mainProcess');
                if (m) main = ownText(m);
                var c = row.querySelector('td.coreProcess');
                if (c) core = ownText(c);
                var nameCell = row.querySelector('td.lineItemName');
                if (!nameCell) continue;
                var anchor = nameCell.querySelector('a');
                var name = ((anchor || nameCell).textContent || '').trim().replace(/\s+/g, ' ');
                var ids = [];
                var popup = anchor && /firePopup\('([^']*)','([^']*)'/.exec(anchor.getAttribute('onmouseover') || '');
                if (popup) ids = popup[2].split('#').map(function (x) { return x.trim(); }).filter(function (x) { return /^\d+$/.test(x); });
                var unit = row.querySelector('td.unitType');
                out.push({
                    id: row.id || null, name: name, main_process: main, core_process: core,
                    unit: unit ? (unit.textContent || '').trim() : null,
                    volume: pprNumber(row, 'actualVolume'),
                    hours: pprNumber(row, 'actualTimeSeconds'),
                    rate: pprNumber(row, 'actualProductivity'),
                    plan_rate: pprNumber(row, 'planProductivity'),
                    plan_hours: pprNumber(row, 'timeAtPlanRateSeconds'),
                    process_ids: ids
                });
            }
        }
        return out;
    }

    /* The roster's columns are read by their header text. Its classes
       are not to be trusted: the real report marks the Exempt column
       "shiftPattern" too, so reading by class would put Y/N where the
       shift pattern belongs for half the site. */
    function parseRosterPage(html) {
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var table = null;
        var tables = doc.querySelectorAll('table');
        for (var t = 0; t < tables.length && !table; t++) {
            var map = gridIndex(tables[t]);
            if (map && 'user id' in map && 'employee id' in map) table = { el: tables[t], map: map };
        }
        if (!table) return [];
        var fields = {
            employee_id: 'employee id', user_id: 'user id', name: 'employee name',
            department_id: 'department id', start_date: 'employment start date',
            employment_type: 'employment type', status: 'employee status', manager: 'manager name',
            job_title: 'job title', management_area_id: 'management area id', shift_pattern: 'shift pattern'
        };
        var out = [];
        var rows = table.el.querySelectorAll('tbody tr');
        for (var r = 0; r < rows.length; r++) {
            var cells = rows[r].children;
            var row = {};
            Object.keys(fields).forEach(function (k) {
                var i = table.map[fields[k]];
                row[k] = i !== undefined && cells[i] ? (cells[i].textContent || '').trim().replace(/\s+/g, ' ') : null;
            });
            if (row.user_id) out.push(row);
        }
        return out;
    }

    function pprDayUrl(warehouseId, day) {
        return 'https://fclm-portal.amazon.com/reports/processPathRollup?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&spanType=Day&startDateDay=' + encodeURIComponent(day.replace(/-/g, '/'))
            + '&employmentType=AllEmployees';
    }

    /* One line: the test harness lifts top-level constants line by line. */
    var ROSTER_COLUMNS = ['Employee ID', 'User ID', 'Employee Name', 'Department ID', 'Employment Start Date', 'Employment Type', 'Employee Status', 'Manager Name', 'Job Title', 'Management Area ID', 'Shift Pattern'];

    function rosterPageUrl(warehouseId) {
        var url = 'https://fclm-portal.amazon.com/employee/employeeRoster?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&employeeStatusActive=true&_employeeStatusActive=on&_employeeStatusLeaveOfAbsence=on'
            + '&employeeStatusExempt=true&_employeeStatusExempt=on'
            + '&employeeTypeAmzn=true&_employeeTypeAmzn=on&employeeTypeTemp=true&_employeeTypeTemp=on&_employeeType3Pty=on';
        ROSTER_COLUMNS.forEach(function (c) {
            url += '&' + encodeURIComponent(c).replace(/%20/g, '+') + '=' + encodeURIComponent(c).replace(/%20/g, '+');
        });
        return url + '&hideColumns=Photo&submit=true';
    }

    function postJson(url, body) {
        return fetch(url, {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        }).then(function (r) { return r.json(); });
    }

    var syncState = { running: false };
    var SYNC_EVERY_MS = 30 * 60 * 1000;

    /* A fetch that also records how long FCLM took and how much it sent,
       so the console can show where a slow sync spends its time. */
    function timedFetch(url, stats) {
        var t0 = Date.now();
        return fetchText(url).then(function (text) {
            var ms = Date.now() - t0;
            stats.reports += 1;
            stats.ms += ms;
            stats.bytes += (text || '').length;
            if (ms > stats.slowest_ms) { stats.slowest_ms = ms; stats.slowest = url.split('?')[0].split('/').pop(); }
            return text;
        });
    }

    /* FCLM keeps intraday detail for about five weeks. An older day asked
       for as an intraday window comes back with nobody on it, so the
       server plans those days as spanType=Day: FCLM's own calendar day. */
    function rollupDayUrl(warehouseId, processId, day) {
        return 'https://fclm-portal.amazon.com/reports/functionRollup?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&processId=' + encodeURIComponent(processId)
            + '&spanType=Day&startDateDay=' + encodeURIComponent(day.replace(/-/g, '/'));
    }

    function rollupWeekUrl(warehouseId, processId, weekStart) {
        return 'https://fclm-portal.amazon.com/reports/functionRollup?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&processId=' + encodeURIComponent(processId)
            + '&spanType=Week&startDateWeek=' + encodeURIComponent(weekStart.replace(/-/g, '/'));
    }

    function pprWeekUrl(warehouseId, weekStart) {
        return 'https://fclm-portal.amazon.com/reports/processPathRollup?reportFormat=HTML'
            + '&warehouseId=' + encodeURIComponent(warehouseId)
            + '&spanType=Week&startDateWeek=' + encodeURIComponent(weekStart.replace(/-/g, '/'))
            + '&employmentType=AllEmployees';
    }

    /* The span a report actually covers, from its own header line —
       "SCN2 | Stow to Prime[1003016] | Day 2026/11/27". A week read is
       only stored as a week if FCLM says it is one: asking for a span it
       does not honour would otherwise file one day's hours as a week's. */
    function reportSpan(html) {
        var m = /\|\s*(Day|Week|Month|Intraday)\s+(\d{4})\/(\d{2})\/(\d{2})/.exec(html || '');
        return m ? { span: m[1].toLowerCase(), start: m[2] + '-' + m[3] + '-' + m[4] } : null;
    }

    /* Which process paths did any work, from the Process Path Rollup:
       every line item names the paths behind it, so a path whose every
       line shows no hours had nobody on it, and its rollup — a couple of
       megabytes of FCLM's time — can be skipped. A path the PPR does not
       mention at all is read anyway: no news is not proof of no work. */
    function activePaths(processes, ppr) {
        var known = {}, active = {};
        (ppr || []).forEach(function (item) {
            (item.process_ids || []).forEach(function (id) {
                id = String(id).replace(/^0+/, '');
                known[id] = true;
                if ((item.hours || 0) > 0) active[id] = true;
            });
        });
        var read = [], skipped = [];
        processes.forEach(function (p) {
            var id = String(p.process_id).replace(/^0+/, '');
            if (known[id] && !active[id]) skipped.push(p.key); else read.push(p);
        });
        return { read: read, skipped: skipped };
    }

    function syncSpan(plan, unit) {
        var isWeek = unit.kind === 'week';
        var label = isWeek ? 'week of ' + unit.week_start : unit.date;
        var rows = [], failed = [], spans = [];
        var stats = { reports: 0, ms: 0, bytes: 0, slowest_ms: 0, slowest: null, skipped: 0 };
        var started = Date.now();
        var pprUrl = isWeek ? pprWeekUrl(plan.warehouse_id, unit.week_start) : pprDayUrl(plan.warehouse_id, unit.date);
        announce({ phase: 'fclm-day', date: label, done: 0, total: plan.processes.length });
        return timedFetch(pprUrl, stats)
            .then(parsePPR)
            .catch(function (e) { log('fclm ppr failed', e); failed.push('ppr'); return []; })
            .then(function (ppr) {
                var paths = activePaths(plan.processes, ppr);
                stats.skipped = paths.skipped.length;
                var done = paths.skipped.length;
                announce({ phase: 'fclm-day', date: label, done: done, total: plan.processes.length });
                return runPooled(paths.read, plan.concurrency || 5, function (process) {
                    var url = isWeek ? rollupWeekUrl(plan.warehouse_id, process.process_id, unit.week_start)
                        : unit.span === 'day' ? rollupDayUrl(plan.warehouse_id, process.process_id, unit.date)
                        : rollupUrl(plan.warehouse_id, process.process_id, new Date(unit.window_start), new Date(unit.window_end));
                    return timedFetch(url, stats)
                        .then(function (html) {
                            var span = reportSpan(html);
                            if (span) spans.push(span);
                            parseRollup(html, process).forEach(function (r) {
                                rows.push({
                                    employee_id: r.employee_id, process_key: process.key,
                                    process_id: process.process_id, function_name: r.function_name,
                                    function_id: r.function_id,
                                    paid_hours: r.paid_hours, units: r.units, unit_type: r.unit_type
                                });
                            });
                        })
                        .catch(function (e) { log('fclm rollup failed', process.key, e); failed.push(process.key); })
                        .then(function () {
                            done += 1;
                            announce({ phase: 'fclm-day', date: label, done: done, total: plan.processes.length });
                        });
                }).then(function () {
                    stats.seconds = Math.round((Date.now() - started) / 100) / 10;
                    var body = { rows: rows, ppr: ppr, failed: failed, skipped: paths.skipped,
                                 timing: stats, reader_version: READER_VERSION };
                    if (isWeek) {
                        body.week_start = unit.week_start;
                        body.spans = spans;
                        return postJson(FCLM_WEEK_URL, body);
                    }
                    body.date = unit.date;
                    body.span = unit.span || 'intraday';
                    body.spans = spans;
                    body.window_start = unit.window_start;
                    body.window_end = unit.window_end;
                    return postJson(FCLM_DAY_URL, body);
                });
            });
    }

    function syncDay(plan, day) { return syncSpan(plan, { kind: 'day', date: day.date, span: day.span, window_start: day.window_start, window_end: day.window_end }); }

    function fclmDailySync(force) {
        if (syncState.running) return Promise.resolve(null);
        var key = 'ldisFclmSyncCheckedAt';
        try {
            if (!force && Date.now() - Number(localStorage.getItem(key) || 0) < SYNC_EVERY_MS) return Promise.resolve(null);
            localStorage.setItem(key, String(Date.now()));
        } catch (e) { /* storage blocked: check every page, which is still bounded by the server's plan */ }
        syncState.running = true;
        var summary = { days: [], roster: null };
        return fetch(FCLM_PLAN_URL, { credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (plan) {
                if (!plan || !plan.allowed) return summary;
                var chain = Promise.resolve();
                if (plan.roster_due) {
                    chain = chain.then(function () {
                        announce({ phase: 'fclm-roster' });
                        return fetchText(rosterPageUrl(plan.warehouse_id))
                            .then(function (html) { return postJson(FCLM_ROSTER_URL, { rows: parseRosterPage(html) }); })
                            .then(function (result) { summary.roster = result; })
                            .catch(function (e) { log('fclm roster failed', e); });
                    });
                }
                (plan.days || []).forEach(function (day) {
                    chain = chain.then(function () {
                        return syncDay(plan, day)
                            .then(function (result) { summary.days.push(result); })
                            .catch(function (e) { log('fclm day failed', day.date, e); });
                    });
                });
                (plan.weeks || []).forEach(function (week) {
                    chain = chain.then(function () {
                        return syncSpan(plan, { kind: 'week', week_start: week.week_start })
                            .then(function (result) { summary.days.push(result); })
                            .catch(function (e) { log('fclm week failed', week.week_start, e); });
                    });
                });
                return chain.then(function () { return summary; });
            })
            .catch(function (e) { log('fclm sync failed', e); return summary; })
            .then(function (result) {
                syncState.running = false;
                announce({ phase: 'fclm-done', result: result });
                document.dispatchEvent(new CustomEvent('ldis-fclm-synced', { detail: result }));
                return result;
            });
    }

    window.ldisFclmSync = fclmDailySync;
    /* Answer at once, whatever happens next: a page asking for a sync
       while the automatic one is already reading FCLM used to hear
       nothing for minutes and conclude no script was installed. */
    document.addEventListener('ldis-fclm-sync', function () {
        announce({ phase: 'fclm-ack', running: syncState.running, version: READER_VERSION });
        if (!syncState.running) fclmDailySync(true);
    });
    document.addEventListener('ldis-fclm-ping', function () {
        announce({ phase: 'fclm-present', running: syncState.running, version: READER_VERSION });
    });

    /* --------------------------------------------------------------- */

    function sweep(force) {
        if (state.running) return Promise.resolve();
        state.running = true;
        announce({ phase: 'starting' });

        return fetch(CONFIG_URL, { credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (config) {
                var to = new Date();
                var from = new Date(to.getTime() - (config.window_minutes || 30) * 60000);
                var processes = config.processes || [];
                announce({ phase: 'fetching', total: processes.length });

                var rows = [];
                var done = 0;

                /* Two whole-site reports, neither waiting on the other.
                   The rollup says what the floor is doing; attendance
                   says who is in the building. Run one after the other
                   they cost the sum of both, and a manager watching a
                   chip tick over notices. */
                var rollup = runPooled(processes, 3, function (process) {
                    return fetchText(rollupUrl(config.warehouse_id, process.process_id, from, to))
                        .then(function (html) {
                            rows = rows.concat(parseRollup(html, process));
                        })
                        .catch(function (e) { log('process failed', process.key, e); })
                        .then(function () {
                            done += 1;
                            announce({ phase: 'fetching', done: done, total: processes.length });
                        });
                });
                var attendance = config.clock
                    ? attendanceRead(config).catch(function (e) {
                        log('attendance failed', e); return null;
                    })
                    : Promise.resolve(null);

                return Promise.all([rollup, attendance]).then(function (both) {
                    announce({ phase: 'resolving', rows: rows.length });
                    return resolveLogins(rows).then(function () { return both[1]; });
                }).then(function (attendanceEntries) {
                    if (!config.stations) return attendanceEntries;
                    announce({ phase: 'stations' });
                    return attachStations(rows, config.warehouse_id)
                        .catch(function () { return 0; })
                        .then(function () { return attendanceEntries; });
                }).then(function (attendanceEntries) {
                    announce({ phase: 'posting', rows: rows.length });
                    /* Both posts go at once, and both have to land before
                       the task pass is asked who is still unaccounted
                       for — that question is answered from what the
                       console now holds, so asking it early would get
                       the whole team back. */
                    return Promise.all([
                        fetch(POST_URL, {
                            method: 'POST',
                            credentials: 'same-origin',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({
                                window_start: from.toISOString(),
                                window_end: to.toISOString(),
                                reader_version: READER_VERSION,
                                rows: rows
                            })
                        }).then(function (r) { return r.json(); }),
                        attendancePost(config, attendanceEntries)
                            .catch(function (e) { log('attendance post failed', e); return null; })
                    ]);
                }).then(function (posted) {
                    var result = posted[0] || {};
                    result.attendance = posted[1];
                    log('swept', result);
                    if (!config.clock) return result;
                    var marker = document.getElementById('ldisFloorMarker');
                    var scope = marker ? marker.dataset.scope : null;
                    announce({ phase: 'tasks' });
                    return clockPass(config, scope)
                        .catch(function (e) { log('task pass failed', e); return null; })
                        .then(function (clock) {
                            result.clock = clock;
                            return result;
                        });
                }).then(function (result) {
                    state.lastRun = Date.now();
                    announce({ phase: 'done', result: result });
                    document.dispatchEvent(new CustomEvent('ldis-floor-updated', { detail: result }));
                });
            })
            .catch(function (e) {
                log('sweep failed', e);
                announce({ phase: 'failed', error: String(e && e.message || e) });
            })
            .then(function () { state.running = false; });
    }

    window.ldisFloorSweep = sweep;
    document.addEventListener('ldis-floor-sweep', function () { sweep(true); });

    /* A page that wants the floor says so by carrying the marker; the
       script does nothing on any other page in the console. */
    function autoRun() {
        /* Photos are repaired on any page that has them, sweep or no
           sweep: a face that FCLM would not serve the console's own
           request for is the one thing this script can fix without
           touching FCLM's reports at all. */
        watchPhotos();
        repairPhotos(document).catch(function () {});
        /* The daily FCLM sync, from any console page: the server says
           whether anything is due and whether this person may post it. */
        fclmDailySync(false);
        if (!document.getElementById('ldisFloorMarker')) return;
        announce({ phase: 'present' });
        var stamp = Number(document.getElementById('ldisFloorMarker').dataset.ageSeconds || '99999');
        if (stamp > 240) sweep(false);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', autoRun);
    } else {
        autoRun();
    }
})();
