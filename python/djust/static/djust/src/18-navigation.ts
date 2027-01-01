
// ============================================================================
// Navigation — URL State Management (live_patch / live_redirect)
// ============================================================================


import { djustQueryParams } from './00b-core-constants.ts';
import { isWSConnected } from './02-response-handler.ts';
import { findPageViewContainer, liveViewWS } from './03-websocket.ts';
import { _scanSet } from './09-event-binding.ts';
import { replaceContainerHtml } from './12-vdom-patch.ts';
(function () {

    function isNavigationConnected() {
        return isWSConnected() || (liveViewWS && liveViewWS.enabled && liveViewWS.viewMounted &&
            liveViewWS.eventSource && liveViewWS.eventSource.readyState === EventSource.OPEN);
    }

    /** Whether this page is a LiveView, and not only a page with lazy views in it. */
    function _hasPageView() {
        return !!findPageViewContainer() || Array.from(
            document.querySelectorAll('[dj-root]:not(html):not(head)')
        ).some((el) => !el.closest('[dj-lazy], [data-djust-target]'));
    }

    // hx-boost swaps the page body, which can neither start nor end a page
    // view. A boosted link to or from a LiveView page loads the page instead.
    document.addEventListener('htmx:beforeRequest', function (event) {
        const detail = (event as CustomEvent).detail || {};
        const config = detail.requestConfig || {};
        if (!config.boosted || config.verb !== 'get' || !detail.pathInfo) return;
        const url = new URL(detail.pathInfo.finalRequestPath, window.location.href);
        if (!_hasPageView() && !resolveLiveViewPath(url.pathname)) return;
        const safe = window.djust.safeNavigationTarget(url.toString());
        if (!safe) return;
        event.preventDefault();
        window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
    });

    /** Set a query parameter; a list becomes a repeated key, as Django reads it. */
    function _setParam(searchParams: URLSearchParams, key: string, value: any) {
        const values = (Array.isArray(value) ? value : [value])
            .filter((item) => item !== null && item !== undefined && item !== '');
        if (!values.length) return;
        searchParams.delete(key);
        values.forEach((item) => searchParams.append(key, String(item)));
    }

    let _pendingHash = '';

    /** Scroll to `hash`'s element. False when the page has none. */
    function _scrollToHash(hash: any) {
        let id = hash.slice(1);
        try {
            id = decodeURIComponent(id);
        } catch (_e) { /* not percent-encoded: use it as written */ }
        const target = id && document.getElementById(id);
        if (target) target.scrollIntoView({ behavior: 'instant' });
        return !!target;
    }

    /** The new view is in the page: scroll to the anchor its URL named. */
    function scrollToPendingHash() {
        const hash = _pendingHash;
        _pendingHash = '';
        if (hash && hash === window.location.hash) _scrollToHash(hash);
    }

    /**
     * Handle navigation commands from the server.
     *
     * Called when the server sends a { type: "navigation", ... } message
     * after a handler calls live_patch() or live_redirect().
     */
    function handleNavigation(data: ServerFrame) {
        // data.action (sent alongside type:"navigation") distinguishes
        // live_patch from live_redirect.
        const action = data.action;
        if (action === 'live_patch') {
            handleLivePatch(data);
        } else if (action === 'live_redirect') {
            handleLiveRedirect(data);
        }
    }

    /**
     * live_patch: Update URL without remounting the view.
     * Uses history.pushState/replaceState.
     */
    function handleLivePatch(data: ServerFrame) {
        const currentUrl = new URL(window.location.href);
        let newUrl;

        if (data.path) {
            newUrl = new URL(data.path, window.location.origin);
        } else {
            newUrl = new URL(currentUrl);
        }

        // Set query params
        if (data.params !== undefined) {
            // Clear existing params and set new ones
            newUrl.search = '';
            for (const [key, value] of Object.entries(data.params || {})) {
                _setParam(newUrl.searchParams, key, value);
            }
        }

        // pushState forbids cross-origin URLs (the browser throws
        // SecurityError). When data.path is an absolute URL whose origin
        // differs from the current page, fall back to a full-page
        // navigation — that's the caller's intent. (#1599)
        if (newUrl.origin !== window.location.origin) {
            // Validate scheme/origin before the hard navigation. A
            // `javascript:`/`data:` data.path parses to an opaque origin that
            // is `!== location.origin`, so it lands here — reject it (finding
            // #16, #1646). Legit absolute http(s) sister-site URLs pass.
            const safe = window.djust.safeNavigationTarget(newUrl.toString());
            if (!safe) {
                if (globalThis.djustDebug) {
                    console.warn('[LiveView] live_patch rejected unsafe target: %s', newUrl.toString());
                }
                return;
            }
            if (globalThis.djustDebug) {
                console.log(
                    '[LiveView] live_patch cross-origin → full-page nav: %s',
                    safe,
                );
            }
            window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
            return;
        }

        const method = data.replace ? 'replaceState' : 'pushState';
        // eslint-disable-next-line security/detect-object-injection
        window.history[method]({ djust: true }, '', newUrl.toString());
        _setRenderedPathname(newUrl.pathname, newUrl.search);

        if (globalThis.djustDebug) console.log(`[LiveView] live_patch: ${method} → ${newUrl.toString()}`);
    }

    /**
     * live_redirect: Navigate to a different view over the same WebSocket.
     * Updates URL, then sends a mount message for the new view.
     */
    function handleLiveRedirect(data: ServerFrame) {
        // Start page loading bar for live_redirect navigation
        if (window.djust.pageLoading && window.djust.pageLoading.enabled) {
            window.djust.pageLoading.start();
        }

        const newUrl = new URL(data.path, window.location.origin);

        if (data.params) {
            for (const [key, value] of Object.entries(data.params)) {
                _setParam(newUrl.searchParams, key, value);
            }
        }

        // pushState forbids cross-origin URLs (the browser throws
        // SecurityError). When data.path is an absolute URL whose origin
        // differs from the current page (e.g. a dj-navigate link pointing
        // at a sister site), fall back to a full-page navigation. (#1599)
        if (newUrl.origin !== window.location.origin) {
            // Validate scheme/origin before the hard navigation. A
            // `javascript:`/`data:` data.path parses to an opaque origin that
            // is `!== location.origin`, so it lands here — reject it (finding
            // #16, #1646). Legit absolute http(s) sister-site URLs pass.
            const safe = window.djust.safeNavigationTarget(newUrl.toString());
            if (!safe) {
                if (globalThis.djustDebug) {
                    console.warn('[LiveView] live_redirect rejected unsafe target: %s', newUrl.toString());
                }
                // Stop the page-loading bar we started above.
                if (window.djust.pageLoading && window.djust.pageLoading.enabled) {
                    window.djust.pageLoading.finish?.(); // no stop() exists (#2965)
                }
                return;
            }
            if (globalThis.djustDebug) {
                console.log(
                    '[LiveView] live_redirect cross-origin → full-page nav: %s',
                    safe,
                );
            }
            // Stop the page-loading bar we started above; the full nav
            // will trigger the browser's own progress indicator.
            if (window.djust.pageLoading && window.djust.pageLoading.enabled) {
                window.djust.pageLoading.finish?.(); // no stop() exists (#2965)
            }
            window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
            return;
        }

        // Clear the prefetch set so links on the new view are re-eligible for
        // prefetching. Done here (same-origin, both the SPA-mount and the
        // full-page-nav branch) — on a full nav the JS context is torn down
        // anyway so this is harmless; on the SPA mount it frees the previous
        // view's prefetched URLs. (Kept unconditional for same-origin to match
        // the pre-#1934 contract; the strand fix below must not gate it.)
        window.djust._prefetch?.clear();

        // Resolve the LiveView for the target path FIRST, BEFORE touching
        // history. (#1934) The route map (auth-filtered, derived from the
        // Django URLconf) only contains LiveView routes — a plain Django view
        // (TemplateView, etc.) is correctly excluded by
        // `_walk_liveview_routes` (routing.py: `if not issubclass(view_cls,
        // LiveView): continue`). So a route-map miss means "this target is NOT
        // a LiveView" and must be a full-page navigation. If we pushState
        // before this check, a non-LiveView target strands the page: the URL
        // bar moves but no DOM swap happens and the previous LiveView stays
        // mounted.
        //
        // CRITICAL (#1934, symptom-up): use the STRICT resolver
        // (route map only) here, NOT resolveViewPath(). resolveViewPath() has a
        // container fallback (returns the CURRENT [dj-view]'s view when the
        // route map misses) that is documented "only works for live_patch, not
        // cross-view navigation". For a cross-view live_redirect to a
        // non-LiveView, that fallback returns the SOURCE view (truthy), so the
        // SPA branch would re-mount the OLD view under the NEW URL — the exact
        // strand the reporter saw (URL=/onboarding/, but the jira view mounts).
        // The server's #1647 guard (_resolve_view_path_from_url) also returns
        // None for a non-LiveView URL and keeps the stale client-supplied view,
        // so the client must make the full-nav decision here.
        // A page that only holds lazy views (an ordinary Django page) has no
        // page view to replace, so it loads the target as a new page too.
        const viewPath = isNavigationConnected() && _hasPageView()
            ? resolveLiveViewPath(newUrl.pathname) : null;

        if (!viewPath) {
            // Non-LiveView target (or no WS connection) → full-page
            // navigation. The URL was NEVER changed (pushState is deferred
            // into the SPA branch below), so the browser load is the single
            // source of truth — no stranded "URL moved, DOM stale" state.
            // newUrl is same-origin here (cross-origin returned above) but is
            // still data.path-derived — validate via the shared guard, exactly
            // as the cross-origin branch does (finding #16).
            const safe = window.djust.safeNavigationTarget(newUrl.toString());
            if (safe) {
                if (globalThis.djustDebug) {
                    console.log('[LiveView] live_redirect non-LiveView target → full-page nav: %s', safe);
                }
                // Stop the page-loading bar we started above; the full nav
                // will trigger the browser's own progress indicator (matches
                // the cross-origin branch's stop semantics).
                if (window.djust.pageLoading && window.djust.pageLoading.enabled) {
                    window.djust.pageLoading.finish?.(); // no stop() exists (#2965)
                }
                window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
            } else {
                if (globalThis.djustDebug) {
                    console.warn('[LiveView] live_redirect fallback rejected unsafe target: %s', newUrl.toString());
                }
                // Stop the page-loading bar — we are not navigating.
                if (window.djust.pageLoading && window.djust.pageLoading.enabled) {
                    window.djust.pageLoading.finish?.(); // no stop() exists (#2965)
                }
            }
            return;
        }

        // Target IS a LiveView and the WS is connected → SPA mount over the
        // existing WebSocket. Now (and only now) it is safe to change history,
        // since the DOM swap will follow via the mount frame.
        // The page being left, read BEFORE pushState moves location to the
        // destination: its state snapshot is captured under this key
        // (pathname + query, #2949 / ADR-038 E3-8). Read after pushState it
        // named the destination, so the capture below found no snapshot to store.
        const fromUrl = window.location.pathname + window.location.search;
        const method = data.replace ? 'replaceState' : 'pushState';
        // eslint-disable-next-line security/detect-object-injection
        window.history[method]({ djust: true, redirect: true }, '', newUrl.toString());
        _setRenderedPathname(newUrl.pathname, newUrl.search);

        // Move the active-nav highlight immediately (the URL is now current),
        // rather than waiting for the WS mount round-trip. (#1756)
        updateAriaCurrent();

        // Scroll to top on navigation. An anchor is in the page being mounted,
        // so it waits for that (scrollToPendingHash).
        _pendingHash = newUrl.hash;
        window.scrollTo({ top: 0, behavior: 'instant' });

        if (globalThis.djustDebug) console.log(`[LiveView] live_redirect: ${method} → ${newUrl.toString()}`);

        // Send a mount request for the new view path over the existing WebSocket
        // The server will unmount the old view and mount the new one.
        //
        // Sticky LiveViews (Phase B): BEFORE the outbound
        // live_redirect_mount message, detach any [dj-sticky-view]
        // subtrees into the module-local stash so they survive the
        // mount-frame innerHTML replacement. If stashing happens AFTER
        // the mount frame arrives, the subtree has already been destroyed.
        if (window.djust.stickyPreserve && window.djust.stickyPreserve.stashStickySubtrees) {
            window.djust.stickyPreserve.stashStickySubtrees();
        }

        // State-snapshot capture (v0.6.0) — fire the public event
        // so 46-state-snapshot.ts can post the current view's
        // public state to the SW cache BEFORE this URL leaves.
        try {
            window.dispatchEvent(new CustomEvent('djust:before-navigate', {
                detail: { fromUrl: fromUrl, toUrl: newUrl.pathname },
            }));
        } catch (_e) { /* CustomEvent may fail in old environments */ }

        const urlParams = djustQueryParams(newUrl.search);
        const outgoing: Params = {
            type: 'live_redirect_mount',
            view: viewPath,
            params: urlParams,
            url: newUrl.pathname,
        };
        // Attach pending state-snapshot (populated by popstate
        // handler in 46-state-snapshot.ts when the user hits back).
        if (window.djust && window.djust._pendingStateSnapshot) {
            outgoing.state_snapshot = window.djust._pendingStateSnapshot;
            window.djust._pendingStateSnapshot = null;
        }
        liveViewWS!.liveRedirectMount(outgoing); // #2705: the view-replacement boundary
    }

    /**
     * Resolve a URL path to a view path using the route map.
     *
     * The route map is populated by live_session() via a <script> tag
     * or by data attributes on the container.
     */
    /**
     * STRICT resolution: look up ``pathname`` in the route map ONLY (exact
     * match, then ``:param`` pattern match). Returns ``null`` on a miss —
     * NO container fallback.
     *
     * The route map (auto-derived from the Django URLconf, #1733, and merged
     * with ``live_session()`` entries) contains ONLY djust LiveView routes —
     * ``_walk_liveview_routes`` (routing.py) excludes non-LiveViews. So a miss
     * authoritatively means "not a LiveView".
     *
     * Use this for the CROSS-VIEW live_redirect decision (#1934): a non-LiveView
     * target must fall through to a full-page navigation, never re-mount the
     * current (source) view. ``resolveViewPath`` (below) adds a container
     * fallback for the live_patch same-view case, which is WRONG for cross-view
     * navigation.
     */
    function resolveLiveViewPath(pathname: string) {
        // As of #1733 the route map is auto-derived from the Django URLconf and
        // auto-emitted by {% djust_client_config %}; live_session() entries are
        // merged in as well.
        const routeMap = window.djust._routeMap || {};

        // #1361 — `pathname` is user-controllable (URL path). With the route
        // map now populated on EVERY page by default (#1733), the lookup must
        // be prototype-pollution-immune. We walk OWN enumerable entries via
        // `Object.entries` (never `routeMap[pathname]` bracket-indexing), so
        // a polluted `Object.prototype` (e.g. `Object.prototype.toString`)
        // and inherited keys like `constructor` can never resolve to a view.
        // Do NOT reintroduce `routeMap[pathname]` here — it would reopen #1361.
        for (const [routePath, viewPath] of Object.entries(routeMap)) {
            if (routePath === pathname) return viewPath;
        }

        // Try pattern matching (for paths with parameters like /items/42/)
        for (const [pattern, viewPath] of Object.entries(routeMap)) {
            if (pattern.includes(':')) {
                // Convert Django-style pattern to regex
                // e.g., "/items/:id/" → /^\/items\/([^\/]+)\/$/
                // Pattern source is the route map populated server-side by
                // `live_session()` (developer-authored URL config), not
                // user input. The transformation always replaces `:name`
                // with the literal `([^/]+)` group — no nested
                // quantifiers, no user-supplied alternation, no ReDoS
                // surface. Safe to construct.
                const regexStr = pattern.replace(/:([^/]+)/g, '([^/]+)');
                // eslint-disable-next-line security/detect-non-literal-regexp
                const regex = new RegExp('^' + regexStr + '$');
                if (regex.test(pathname)) {
                    return viewPath;
                }
            }
        }

        return null;
    }

    function resolveViewPath(pathname: string) {
        // Strict route-map resolution first.
        const fromRouteMap = resolveLiveViewPath(pathname);
        if (fromRouteMap) return fromRouteMap;

        // Fallback: check the current container's dj-view
        // (only works for live_patch, not cross-view navigation — cross-view
        // callers must use resolveLiveViewPath, #1934).
        const container = findPageViewContainer(); // #2632: never a sticky root's ""
        if (container) {
            return container.getAttribute('dj-view');
        }

        return null;
    }

    /**
     * Answer the browser's back/forward (popstate): send url_change to server.
     *
     * 13c-chunk-loader.ts listens for the event and calls this, loading this
     * module first when it has to. The listener is the core's so that it runs
     * before the one of 46-state-snapshot.ts, whichever chunk loaded first.
     *
     * Fix #2: the handler is async so the state-snapshot lookup can be
     * awaited BEFORE sending ``live_redirect_mount`` — the synchronous
     * version captured ``_pendingStateSnapshot`` before the async
     * lookup populated it, causing the first popstate to go out without
     * its cached snapshot.
     *
     * Fix #3: before the live_redirect_mount goes out we also fast-paint
     * cached HTML via ``djust._sw.lookupVdom`` so the user sees
     * something instantly on back-nav; the live WS reply reconciles
     * afterwards via the normal mount handler.
     */
    async function handlePopstate(event: PopStateEvent) {
        // Keep the active-nav highlight in sync on back/forward (the URL is
        // already current here), regardless of WS state. (#1756)
        updateAriaCurrent();
        // An ordinary page with lazy views in it: its history is not djust's.
        if (!_hasPageView()) return;
        // Back can race an SSE replacement before its mount reply. The URL
        // has already changed; do not leave the pending page under that URL.
        if (liveViewWS && liveViewWS.eventSource && !liveViewWS.viewMounted) {
            window.location.reload();
            return;
        }
        // Nothing mounted to answer (HTTP-only mode, or a dropped connection):
        // load the page the address bar now names, or the old one would stay
        // under it. A change of the anchor alone needs neither.
        if (!liveViewWS || !liveViewWS.viewMounted || !isNavigationConnected()) {
            if (window.location.pathname + window.location.search !== _renderedCacheKey) {
                window.location.reload();
            }
            return;
        }
        _pendingHash = '';

        const url = new URL(window.location.href);
        const params = djustQueryParams(url.search);

        // Redirect (different path → remount) vs patch (same path, different
        // params → url_change). The pathname is the thing that decides it. The
        // `redirect` flag is still honoured so an explicit same-path
        // live_redirect still remounts, but it is no longer the only signal:
        // the entry the browser created on load has no state at all.
        const cameFrom = _renderedPathname;
        // ADR-038 E3-8: the cache key of the page being left includes its query.
        const cameFromKey = _renderedCacheKey;
        const destinationKey = url.pathname + url.search;
        _setRenderedPathname(url.pathname, url.search);
        const isRedirect = (event.state && event.state.redirect) || url.pathname !== cameFrom;

        if (isRedirect) {
            // Different view — need to remount. STRICT resolution (#1934): the
            // container fallback would return the CURRENT view on a route-map
            // miss, re-mounting the source view under a non-LiveView URL (the
            // back-nav twin of the live_redirect strand, #1646). On a miss we
            // fall through to window.location.reload() below, which loads the
            // (now-current) non-LiveView URL correctly.
            const viewPath = resolveLiveViewPath(url.pathname);
            if (viewPath) {
                // Popstate has already changed location. Capture/invalidate
                // the page we are leaving before looking up the destination.
                window.dispatchEvent(new CustomEvent('djust:before-navigate', {
                    detail: { fromUrl: cameFromKey, toUrl: url.pathname },
                }));
                // Sticky LiveViews (Phase B): detach sticky subtrees
                // into the stash BEFORE the outbound
                // live_redirect_mount message.
                if (window.djust.stickyPreserve && window.djust.stickyPreserve.stashStickySubtrees) {
                    window.djust.stickyPreserve.stashStickySubtrees();
                }

                // Fix #3 — VDOM cache fast-paint. If the SW has a
                // recently-cached HTML snapshot for this URL, paint it
                // into the existing ``[dj-view]`` container NOW so the
                // user sees something instantly. The incoming
                // ``mount`` frame's innerHTML replacement reconciles
                // the DOM shortly after.
                try {
                    if (window.djust && window.djust._sw && typeof window.djust._sw.lookupVdom === 'function') {
                        const vdomReply = await window.djust._sw.lookupVdom(destinationKey);
                        if (vdomReply && vdomReply.hit && !vdomReply.stale && typeof vdomReply.html === 'string') {
                            let fastContainer = findPageViewContainer(); // #2632
                            if (!fastContainer) fastContainer = document.querySelector('[dj-root]:not(html):not(head)');
                            if (fastContainer) {
                                // codeql[js/xss] -- html is server-rendered; only reads from SW cache keyed by same-origin url
                                replaceContainerHtml(fastContainer as HTMLElement, vdomReply.html);
                                window.dispatchEvent(new CustomEvent('djust:vdom-cache-applied', {
                                    detail: { url: url.pathname, version: vdomReply.version },
                                }));
                            }
                        }
                    }
                } catch (_e) { /* fast-paint is best-effort */ }

                // Fix #2 — await the state-snapshot lookup before we
                // send the outbound ``live_redirect_mount`` frame.
                let stateSnapshot = null;
                try {
                    if (window.djust && window.djust._stateSnapshot && typeof window.djust._stateSnapshot.lookupStateForUrl === 'function') {
                        stateSnapshot = await window.djust._stateSnapshot.lookupStateForUrl(destinationKey);
                    } else if (window.djust && window.djust._pendingStateSnapshot) {
                        // Back-compat fallback — if the older async-race
                        // slot happens to be populated, honor it.
                        stateSnapshot = window.djust._pendingStateSnapshot;
                        window.djust._pendingStateSnapshot = null;
                    }
                } catch (_e) { stateSnapshot = null; }

                const outgoing: Params = {
                    type: 'live_redirect_mount',
                    view: viewPath,
                    params: params,
                    url: url.pathname,
                };
                if (stateSnapshot) {
                    outgoing.state_snapshot = stateSnapshot;
                }
                liveViewWS.liveRedirectMount(outgoing); // #2705: the view-replacement boundary
            } else {
                // Fallback
                window.location.reload();
            }
        } else {
            // Same view, different params — send url_change
            liveViewWS.sendMessage({
                type: 'url_change',
                params: params,
                uri: url.pathname + url.search,
            });
        }
    }

    /**
     * Bind dj-patch and dj-navigate directives.
     *
     * Called from bindLiveViewEvents() after DOM updates.
     */
    function _executePatch(el: HTMLElement, patchValue: any, selectValue?: any) {
        // Replace {value} placeholder with the actual value (for selects)
        if (selectValue !== undefined) {
            patchValue = patchValue.replace(/\{value\}/g, encodeURIComponent(selectValue));
        }

        const url = new URL(patchValue, window.location.href);

        // Build new URL by merging params into current URL
        const newUrl = new URL(window.location.href);
        const patchKeys = new Set(url.searchParams.keys());
        patchKeys.forEach((k) => {
            newUrl.searchParams.delete(k);
            url.searchParams.getAll(k).forEach((v) => newUrl.searchParams.append(k, v));
        });
        if (patchValue.startsWith('/')) {
            newUrl.pathname = url.pathname;
        }

        // dj-patch-reload attribute forces full page navigation (opt-in escape hatch).
        // Without a mounted socket or SSE stream (HTTP-only mode, or a click before
        // the mount) nothing could answer a url_change, and the click's default was
        // already prevented: load the URL, whose GET runs handle_params.
        if (el.hasAttribute('dj-patch-reload') || !liveViewWS || !liveViewWS.viewMounted) {
            // newUrl is derived from the dj-patch attribute value — validate via
            // the shared guard so an attacker-influenced dj-patch can't pivot to
            // javascript:/data: DOM-XSS or open-redirect (finding #16).
            const safe = window.djust.safeNavigationTarget(newUrl.toString());
            if (safe) {
                window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
            } else if (globalThis.djustDebug) {
                console.warn('[LiveView] dj-patch-reload rejected unsafe target: %s', newUrl.toString());
            }
            return;
        }

        // WebSocket patch — pushState + url_change for selects, inputs, links, buttons
        window.history.pushState({ djust: true }, '', newUrl.toString());
        _setRenderedPathname(newUrl.pathname, newUrl.search);

        const allParams = djustQueryParams(newUrl.search);
        liveViewWS.sendMessage({
            type: 'url_change',
            params: allParams,
            uri: newUrl.pathname + newUrl.search,
        });
    }

    // Delegated change handler for dj-patch on select/input elements.
    // Bound once on document so it survives DOM replacement by morphdom.
    (function () {
        let _djPatchChangeHandlerInstalled = false;
        function installDjPatchChangeHandler() {
            if (_djPatchChangeHandlerInstalled) return;
            _djPatchChangeHandlerInstalled = true;
            document.addEventListener('change', function (e) {
                const el: any = (e.target as HTMLElement).closest('[dj-patch]');
                if (!el) return;
                if (el.tagName === 'SELECT' || el.tagName === 'INPUT') {
                    _executePatch(el, el.getAttribute('dj-patch'), el.value);
                }
            });
        }
        installDjPatchChangeHandler();
    })();

    /**
     * Which elements already carry a click listener from this module.
     *
     * This used to be a data attribute on the element, and that is wrong for
     * anything inside the mount root. The server's HTML never contains the
     * attribute, so a morph or a patch that reuses the DOM node strips the
     * flag while the listener it recorded stays attached. The next bind pass
     * then saw an unflagged element and added a SECOND listener, so one click
     * pushed two identical history entries and the back button looked dead —
     * it was stepping between duplicates of the same page. Every further
     * patch added another. Element identity is the thing being tracked, so
     * track it by identity: a WeakSet survives attribute stripping, and a
     * node the morph genuinely replaces is a different key and binds once.
     */
    const _patchBound = new WeakSet();
    const _navigateBound = new WeakSet();

    /**
     * A click the browser should handle itself: any mouse button but the
     * primary one, or a modifier that means open-in-new-tab / new-window /
     * download. Intercepting these is how an SPA router breaks Cmd+click.
     */
    function _isModifiedClick(e: MouseEvent) {
        return e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey;
    }

    // `changes` (#4001): a patch's change record; then only the elements it
    // inserted or re-attributed are bound (a bound one keeps its listener).
    function bindNavigationDirectives(_scope: Root, changes: ChangeSet) {
        const scan = (sel: string) => (changes ? _scanSet(sel, changes) : document.querySelectorAll(sel));
        // dj-patch: Update URL params without remount
        // Select/input elements are handled by the delegated document listener above.
        scan('[dj-patch]').forEach(function (el: any) {
            if (_patchBound.has(el as HTMLElement)) return;
            _patchBound.add(el as HTMLElement);

            // Only bind click for non-select elements (links/buttons)
            if (el.tagName !== 'SELECT' && el.tagName !== 'INPUT') {
                el.addEventListener('click', function (e: Event) {
                    if (_isModifiedClick(e as MouseEvent)) return;
                    e.preventDefault();
                    // When dj-patch is used as a boolean attribute on <a> tags
                    // (e.g. <a href="?tab=docs" dj-patch>), the attribute value
                    // is "" and the navigation target is the href.  Fall back to
                    // href so the link destination is respected.
                    let patchValue = el.getAttribute('dj-patch');
                    if (!patchValue && el.tagName === 'A') {
                        patchValue = el.getAttribute('href') || '';
                    }
                    _executePatch(el as HTMLElement, patchValue);
                });
            }
        });

        // dj-navigate: Navigate to a different view
        scan('[dj-navigate]').forEach(function (el: any) {
            if (_navigateBound.has(el as HTMLElement)) return;
            _navigateBound.add(el as HTMLElement);

            el.addEventListener('click', function (e: Event) {
                // A modified or middle click means "open this somewhere else",
                // and the browser can only honour that if we leave the default
                // alone. This used to call preventDefault() first and swallow
                // it, so Cmd/Ctrl+click opened nothing. The delegated
                // auto-navigate listener has always got this right; the
                // directive now uses the same rule.
                if (_isModifiedClick(e as MouseEvent) || !el.getAttribute('dj-navigate')) return;
                e.preventDefault();
                const path = el.getAttribute('dj-navigate');
                handleLiveRedirect({ path: path, replace: false });
            });
        });

        // Keep aria-current="page" in sync with the current URL. A persistent
        // nav usually lives OUTSIDE [dj-root], so dj-navigate's dj-root-only
        // swap never updates a server-rendered active state — this re-derives
        // it client-side. Runs on each call because bindNavigationDirectives is
        // invoked from reinitAfterDOMUpdate (initial load + every SPA mount and
        // patch), so the highlight tracks the current page. (#1756)
        updateAriaCurrent(changes);
    }

    /**
     * Set ``aria-current="page"`` on the ``[dj-navigate]`` link whose path
     * matches the current URL and remove it from the others. Only manages the
     * ``"page"`` value this module sets (never clobbers an app-authored
     * ``aria-current`` of a different value). Cross-origin dj-navigate targets
     * (e.g. a sister-site link) are never "current". Apps style the active link
     * via ``[dj-navigate][aria-current="page"]``.
     */
    // The path the last full sync ran for: while it holds, only links a patch
    // inserted or re-attributed can be out of sync (#4001).
    // `var`: a navigation handler above may run before this line has.
    var _ariaSyncedPath: any = null; // eslint-disable-line no-var
    function updateAriaCurrent(changes?: ChangeSet) {
        const here = window.location.pathname;
        const links = changes && here === _ariaSyncedPath
            ? _scanSet('[dj-navigate]', changes) : document.querySelectorAll('[dj-navigate]');
        if (!changes || here !== _ariaSyncedPath) _ariaSyncedPath = here;
        links.forEach(function (el: any) {
            // A link that carries ``data-dj-nav`` has its own active rule
            // (theme_nav_item: path PREFIX, not equality, and an ``active``
            // class) managed by the theme's components.js, when that script is
            // loaded (it registers window.djustComponents). Applying this exact
            // match too would strip the prefix-active link's aria-current on
            // every patch; without the script (include_js=False) this exact
            // match stays the only sync. (#3318)
            if (el.hasAttribute('data-dj-nav') && window.djustComponents &&
                window.djustComponents.updateNavActive) return;
            let dest;
            try {
                dest = new URL(el.getAttribute('dj-navigate'), window.location.origin);
            } catch (_e) {
                return;
            }
            const isCurrent =
                dest.origin === window.location.origin && dest.pathname === here;
            if (isCurrent) {
                el.setAttribute('aria-current', 'page');
            } else if (el.getAttribute('aria-current') === 'page') {
                el.removeAttribute('aria-current');
            }
        });
    }

    /**
     * auto_navigate (#1734, ADR-021 Stage 2): opt-in Turbo-Drive-style link
     * interception. When enabled (server emits
     * ``<meta name="djust-auto-navigate" content="1">`` from
     * ``DJUST_CONFIG['auto_navigate']``, default ON since v1.1), a SINGLE delegated
     * click listener on ``document`` SPA-navigates plain ``<a href>`` links —
     * but ONLY when the path resolves in the (auth-filtered, #1758) route map.
     * Everything else falls through to normal browser navigation, so non-djust
     * links (admin, logout, external, downloads) and routes the user can't
     * access just load normally.
     *
     * The skip matrix below is correctness-critical (ADR-021): a wrong skip
     * either breaks expected browser behavior (new-tab, downloads) or hijacks a
     * link that should reload. Returning early === "let the browser handle it".
     */
    function _shouldSkipAutoNavigate(e: MouseEvent, link: HTMLAnchorElement) {
        // Another handler already took it (e.g. dj-navigate/dj-patch above).
        if (e.defaultPrevented) return true;
        // Only plain left-clicks; modified clicks mean new tab/window/download.
        if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return true;
        if (!link) return true;
        // Explicit opt-outs on the link or any ancestor.
        if (link.hasAttribute('download')) return true;
        if (link.closest('[data-no-navigate]')) return true;
        const target = link.getAttribute('target');
        if (target && target !== '_self') return true;
        const rel = (link.getAttribute('rel') || '').toLowerCase();
        if (rel.split(/\s+/).indexOf('external') !== -1) return true;
        return false;
    }

    function _handleAutoNavigateClick(e: Event) {
        const link = e.target && (e.target as HTMLElement).closest ? (e.target as HTMLElement).closest('a[href]') : null;
        if (_shouldSkipAutoNavigate(e as MouseEvent, link as HTMLAnchorElement)) return;

        let url;
        try {
            url = new URL(link!.getAttribute('href')!, window.location.href);
        } catch (_e) {
            return; // unparseable href → let the browser deal with it
        }
        // External origin or non-http(s) scheme (mailto:, tel:, …) → browser.
        if (url.origin !== window.location.origin) return;
        if (url.protocol !== 'http:' && url.protocol !== 'https:') return;
        // Same-document hash-only jump → let the browser scroll, don't hijack.
        if (
            url.pathname === window.location.pathname &&
            url.search === window.location.search &&
            url.hash
        ) {
            return;
        }
        // Only intercept paths the (auth-filtered) route map knows are LiveView
        // routes. Unknown paths (admin, plain Django views, routes the user
        // can't access) fall through to a normal navigation the server gates.
        if (!resolveLiveViewPath(url.pathname)) return;
        if (!isNavigationConnected()) return; // no transport → normal nav

        e.preventDefault();
        if (url.pathname === window.location.pathname) {
            // Same view, query-only change → state-preserving url_change (no
            // remount), mirroring the dj-patch wire shape but navigating to the
            // link's EXACT query (replace, not dj-patch's param-merge — a full
            // <a href> is the complete intended target). Falls back to a normal
            // load if the view isn't mounted yet.
            if (!liveViewWS!.viewMounted) {
                // url is already same-origin http(s) (validated at the top of
                // this handler), but route through the shared guard for
                // consistency across all location.href sinks (finding #16).
                const safe = window.djust.safeNavigationTarget(url.toString());
                if (safe) {
                    window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
                } else if (globalThis.djustDebug) {
                    console.warn('[LiveView] auto-navigate rejected unsafe target: %s', url.toString());
                }
                return;
            }
            window.history.pushState({ djust: true }, '', url.pathname + url.search + url.hash);
            _setRenderedPathname(url.pathname, url.search);
            liveViewWS!.sendMessage({
                type: 'url_change',
                params: djustQueryParams(url.search),
                uri: url.pathname + url.search,
            });
            if (url.hash) _scrollToHash(url.hash);
        } else {
            // Cross-view → live_redirect over the existing WebSocket.
            handleLiveRedirect({ path: url.pathname + url.search + url.hash, replace: false });
        }
    }

    /**
     * The pathname the mounted view is currently showing.
     *
     * `popstate` fires AFTER the address bar has changed, so the handler
     * cannot read where it came from — and that is the one thing it needs, to
     * tell "back to a different view, remount" from "back to different query
     * parameters on this view, patch". It used to read a `redirect` flag off
     * the history entry instead, which fails for the entry the BROWSER
     * created on load: that one carries `null`, so the first back after a
     * navigation took the patch branch and left the old view on screen.
     *
     * Stamping that entry would have fixed the symptom and broken `dj-patch`:
     * a patch pushes `{djust: true}` with no `redirect`, so a back from a
     * patched URL to a stamped load entry would take the REMOUNT branch and
     * throw away scroll, inputs and view state where a cheap `url_change`
     * was right. So track the pathname and compare, which is what the
     * handler's own comment always said it was doing.
     */
    // Starts as the URL the client script ran under, not the current one: this
    // module can load later than that, even for the popstate that moved the URL.
    const _firstUrl = window.djust._firstUrl || window.location;
    let _renderedPathname = _firstUrl.pathname;
    // ADR-038 E3-8: pathname + query of the rendered page, the key its
    // service-worker cache entries are stored under.
    let _renderedCacheKey = _firstUrl.pathname + _firstUrl.search;

    function _setRenderedPathname(pathname: string, search: string) {
        const moved = pathname !== _renderedPathname;
        _renderedPathname = pathname;
        _renderedCacheKey = pathname + (typeof search === 'string' ? search : '');
        // Every path that changes what the address bar shows calls this right
        // after history is updated, so it is the one place to announce it. A
        // persistent nav outside [dj-root] (theme_nav_item) re-derives its
        // active state from this; djust:navigate-end is not enough, since the
        // page-loading bar only dispatches it for a cross-view live_redirect
        // with the bar enabled (#3318).
        if (moved && typeof document !== 'undefined') {
            document.dispatchEvent(
                new CustomEvent('djust:path-changed', { detail: { pathname: pathname, search: search } })
            );
        }
    }

    let _autoNavigateInstalled = false;

    function installAutoNavigate() {
        if (_autoNavigateInstalled) return;
        if (typeof document === 'undefined') return;
        const meta = document.querySelector('meta[name="djust-auto-navigate"]');
        if (!meta || meta.getAttribute('content') !== '1') return;
        // One delegated listener for the whole document — survives SPA mounts
        // (no per-element binding to re-run on reinit). Default (bubble) phase
        // so app/dj-navigate handlers that call preventDefault run first and
        // set e.defaultPrevented, which the skip matrix honors.
        document.addEventListener('click', _handleAutoNavigateClick);
        _autoNavigateInstalled = true;
    }

    function _installNavigation() {
        installAutoNavigate();
    }

    if (typeof document !== 'undefined') {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', _installNavigation);
        } else {
            _installNavigation();
        }
    }

    // Expose to djust namespace
    window.djust.navigation = {
        handleNavigation: handleNavigation,
        _handlePopstate: handlePopstate,
        scrollToPendingHash: scrollToPendingHash,
        bindDirectives: bindNavigationDirectives,
        resolveViewPath: resolveViewPath,
        updateAriaCurrent: updateAriaCurrent,
        installAutoNavigate: installAutoNavigate,
        // Exposed for tests + advanced callers; the delegated listener is the
        // supported entry point.
        _handleAutoNavigateClick: _handleAutoNavigateClick,
        _shouldSkipAutoNavigate: _shouldSkipAutoNavigate,
    };

    // Initialize route map
    if (!window.djust._routeMap) {
        window.djust._routeMap = {};
    }
})();
