/* Shared CineHub UI/UX Core — API client, Auth, Toasts, Accessible Modals, Trailer Player & Mobile Nav */
window.CineHub = (function () {
    const API_BASE = ''; // Same-origin Flask backend
    let cachedUser = null;
    let activeDrawer = false;

    function escapeHtml(str) {
        return String(str ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function safeUrl(url, fallback = '') {
        if (!url) return fallback;
        const s = String(url).trim();
        if (s.startsWith('/') && !s.startsWith('//')) return s;
        try {
            const parsed = new URL(s, window.location.origin);
            if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return parsed.href;
        } catch (_) {}
        return fallback;
    }

    function toYouTubeEmbed(url) {
        if (!url) return '';
        const s = String(url).trim();
        try {
            const parsed = new URL(s);
            if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return '';
            const host = parsed.hostname.replace(/^www\./, '').toLowerCase();
            if (host === 'youtube.com' || host === 'youtube-nocookie.com') {
                if (parsed.pathname.startsWith('/embed/')) {
                    const id = parsed.pathname.split('/embed/')[1].split('/')[0];
                    if (/^[A-Za-z0-9_-]{6,20}$/.test(id)) return `https://www.youtube.com/embed/${id}?autoplay=1&rel=0`;
                }
                const v = parsed.searchParams.get('v');
                if (v && /^[A-Za-z0-9_-]{6,20}$/.test(v)) return `https://www.youtube.com/embed/${v}?autoplay=1&rel=0`;
            }
            if (host === 'youtu.be') {
                const id = parsed.pathname.replace(/^\//, '').split('/')[0];
                if (/^[A-Za-z0-9_-]{6,20}$/.test(id)) return `https://www.youtube.com/embed/${id}?autoplay=1&rel=0`;
            }
        } catch (_) {}
        return '';
    }

    async function api(path, options = {}) {
        const cfg = {
            credentials: 'same-origin',
            headers: { ...(options.headers || {}) },
            ...options,
        };
        if (cfg.body && typeof cfg.body === 'object' && !(cfg.body instanceof FormData)) {
            cfg.headers['Content-Type'] = 'application/json';
            cfg.body = JSON.stringify(cfg.body);
        }
        const res = await fetch(`${API_BASE}${path}`, cfg);
        let data = null;
        const ct = res.headers.get('content-type') || '';
        if (ct.includes('application/json')) {
            try { data = await res.json(); } catch (_) { data = {}; }
        } else {
            data = { message: await res.text() };
        }
        if (!res.ok) {
            const err = new Error((data && data.error) || `Request failed (${res.status})`);
            err.status = res.status;
            err.data = data;
            throw err;
        }
        return data;
    }

    async function getCurrentUser() {
        try {
            const data = await api('/api/auth/me');
            if (data && data.authenticated && data.user) {
                cachedUser = data.user;
                localStorage.setItem('currentUser', JSON.stringify(data.user));
                return data.user;
            }
        } catch (_) {
            cachedUser = null;
            localStorage.removeItem('currentUser');
        }
        return null;
    }

    async function logout(redirectTo = '/') {
        try { await api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
        cachedUser = null;
        localStorage.removeItem('currentUser');
        toast('Signed out successfully.', 'info');
        if (redirectTo) setTimeout(() => { window.location.href = redirectTo; }, 320);
    }

    function redirectToLogin(nextUrl) {
        const next = nextUrl || (window.location.pathname + window.location.search);
        window.location.href = `/login?next=${encodeURIComponent(next)}`;
    }

    // -----------------------------------------------------------------------
    // Toast Notifications
    // -----------------------------------------------------------------------
    function ensureToastContainer() {
        let el = document.getElementById('cinehub-toast-container');
        if (!el) {
            el = document.createElement('div');
            el.id = 'cinehub-toast-container';
            el.setAttribute('aria-live', 'polite');
            el.className = 'fixed bottom-20 md:bottom-5 right-4 sm:right-5 z-[10050] flex flex-col gap-2.5 max-w-sm w-[calc(100%-2rem)] pointer-events-none';
            document.body.appendChild(el);
        }
        return el;
    }

    function toast(message, type = 'info', duration = 3800) {
        const container = ensureToastContainer();
        const styles = {
            success: 'bg-emerald-950/95 border-emerald-500/40 text-emerald-100',
            error:   'bg-rose-950/95 border-rose-500/50 text-rose-100',
            warning: 'bg-amber-950/95 border-amber-500/50 text-amber-100',
            info:    'bg-slate-900/95 border-slate-700 text-slate-100',
        };
        const icons = {
            success: 'fa-circle-check text-emerald-400',
            error:   'fa-circle-exclamation text-rose-400',
            warning: 'fa-triangle-exclamation text-amber-400',
            info:    'fa-circle-info text-sky-400',
        };
        const item = document.createElement('div');
        item.setAttribute('role', 'status');
        item.className = `pointer-events-auto border backdrop-blur-xl rounded-2xl px-4 py-3 shadow-2xl flex items-start gap-3 text-xs font-semibold transition-all duration-300 translate-y-2 opacity-0 ${styles[type] || styles.info}`;
        item.innerHTML = `
            <i class="fa-solid ${icons[type] || icons.info} mt-0.5 shrink-0" aria-hidden="true"></i>
            <span class="flex-1 leading-relaxed">${escapeHtml(message)}</span>
            <button type="button" aria-label="Dismiss notification" class="text-slate-400 hover:text-white transition cursor-pointer"><i class="fa-solid fa-xmark" aria-hidden="true"></i></button>
        `;
        const close = () => {
            item.classList.add('opacity-0', 'translate-y-2');
            setTimeout(() => item.remove(), 250);
        };
        item.querySelector('button').onclick = close;
        container.appendChild(item);
        requestAnimationFrame(() => item.classList.remove('opacity-0', 'translate-y-2'));
        if (duration > 0) setTimeout(close, duration);
    }

    // -----------------------------------------------------------------------
    // Accessible Custom Confirmation Modal (replaces native confirm())
    // -----------------------------------------------------------------------
    function confirmModal(opts = {}) {
        const {
            title = 'Are you sure?',
            message = 'Please confirm this action.',
            confirmText = 'Confirm',
            cancelText = 'Cancel',
            variant = 'danger', // 'danger' | 'warning' | 'primary'
        } = opts;

        return new Promise((resolve) => {
            const prevFocus = document.activeElement;
            const iconStyles = {
                danger:  { box: 'bg-rose-500/10 border-rose-500/30 text-rose-400', icon: 'fa-triangle-exclamation', btn: 'bg-rose-600 hover:bg-rose-500 text-white' },
                warning: { box: 'bg-amber-500/10 border-amber-500/30 text-amber-400', icon: 'fa-circle-exclamation', btn: 'bg-amber-500 hover:bg-amber-400 text-slate-950' },
                primary: { box: 'bg-emerald-500/10 border-emerald-500/30 text-emerald-400', icon: 'fa-circle-check', btn: 'bg-emerald-600 hover:bg-emerald-500 text-white' },
            }[variant] || { box: 'bg-rose-500/10 border-rose-500/30 text-rose-400', icon: 'fa-triangle-exclamation', btn: 'bg-rose-600 hover:bg-rose-500 text-white' };

            const overlay = document.createElement('div');
            overlay.className = 'fixed inset-0 z-[10060] flex items-center justify-center bg-black/80 backdrop-blur-md p-4 cine-modal-backdrop';
            overlay.setAttribute('role', 'dialog');
            overlay.setAttribute('aria-modal', 'true');
            const titleId = `cine-confirm-title-${Date.now()}`;
            overlay.setAttribute('aria-labelledby', titleId);

            overlay.innerHTML = `
                <div class="cine-modal-panel cine-card max-w-md w-full p-6 rounded-3xl border border-slate-700/80 shadow-2xl space-y-5">
                    <div class="text-center space-y-2.5">
                        <div class="w-12 h-12 rounded-2xl border flex items-center justify-center text-xl mx-auto ${iconStyles.box}">
                            <i class="fa-solid ${iconStyles.icon}" aria-hidden="true"></i>
                        </div>
                        <h3 id="${titleId}" class="text-lg font-black text-white">${escapeHtml(title)}</h3>
                        <p class="text-xs text-slate-300 leading-relaxed">${escapeHtml(message)}</p>
                    </div>
                    <div class="flex gap-3 pt-1">
                        <button type="button" data-action="cancel" class="flex-1 bg-slate-800 hover:bg-slate-700 text-slate-100 font-bold py-3 rounded-xl text-xs transition cursor-pointer">${escapeHtml(cancelText)}</button>
                        <button type="button" data-action="confirm" class="flex-1 font-black py-3 rounded-xl text-xs transition cursor-pointer shadow-lg ${iconStyles.btn}">${escapeHtml(confirmText)}</button>
                    </div>
                </div>`;

            const cleanup = (result) => {
                document.removeEventListener('keydown', onKey);
                overlay.remove();
                if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
                resolve(result);
            };
            const onKey = (e) => {
                if (e.key === 'Escape') cleanup(false);
            };
            overlay.addEventListener('click', (e) => { if (e.target === overlay) cleanup(false); });
            overlay.querySelector('[data-action="cancel"]').onclick = () => cleanup(false);
            overlay.querySelector('[data-action="confirm"]').onclick = () => cleanup(true);
            document.addEventListener('keydown', onKey);
            document.body.appendChild(overlay);
            overlay.querySelector('[data-action="confirm"]').focus();
        });
    }

    // -----------------------------------------------------------------------
    // Accessible Custom Input Modal (replaces native prompt())
    // -----------------------------------------------------------------------
    function promptModal(opts = {}) {
        const {
            title = 'Enter Details',
            message = '',
            label = 'Value',
            placeholder = '',
            defaultValue = '',
            confirmText = 'Submit',
            cancelText = 'Cancel',
            required = true,
            maxLength = 200,
        } = opts;

        return new Promise((resolve) => {
            const prevFocus = document.activeElement;
            const overlay = document.createElement('div');
            overlay.className = 'fixed inset-0 z-[10060] flex items-center justify-center bg-black/80 backdrop-blur-md p-4 cine-modal-backdrop';
            overlay.setAttribute('role', 'dialog');
            overlay.setAttribute('aria-modal', 'true');
            const titleId = `cine-prompt-title-${Date.now()}`;
            const inputId = `cine-prompt-input-${Date.now()}`;
            overlay.setAttribute('aria-labelledby', titleId);

            overlay.innerHTML = `
                <form class="cine-modal-panel cine-card max-w-md w-full p-6 rounded-3xl border border-slate-700/80 shadow-2xl space-y-4">
                    <div class="flex items-start justify-between gap-3">
                        <div class="space-y-1">
                            <h3 id="${titleId}" class="text-lg font-black text-white">${escapeHtml(title)}</h3>
                            ${message ? `<p class="text-xs text-slate-400 leading-relaxed">${escapeHtml(message)}</p>` : ''}
                        </div>
                        <button type="button" data-action="cancel" aria-label="Close modal" class="w-8 h-8 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 flex items-center justify-center shrink-0 cursor-pointer">
                            <i class="fa-solid fa-xmark text-xs" aria-hidden="true"></i>
                        </button>
                    </div>
                    <div class="space-y-1.5">
                        <label for="${inputId}" class="text-[11px] font-bold text-slate-300 uppercase tracking-wider block">${escapeHtml(label)}</label>
                        <input id="${inputId}" type="text" maxlength="${maxLength}" value="${escapeHtml(defaultValue)}" placeholder="${escapeHtml(placeholder)}"
                               class="w-full bg-slate-950 border border-slate-700 rounded-xl px-4 py-3 text-xs text-white focus:outline-none focus:border-rose-500 transition">
                        <p data-role="error" class="hidden text-[11px] font-semibold text-rose-400"></p>
                    </div>
                    <div class="flex gap-3 pt-1">
                        <button type="button" data-action="cancel" class="flex-1 bg-slate-800 hover:bg-slate-700 text-slate-100 font-bold py-3 rounded-xl text-xs transition cursor-pointer">${escapeHtml(cancelText)}</button>
                        <button type="submit" class="flex-1 bg-rose-600 hover:bg-rose-500 text-white font-black py-3 rounded-xl text-xs transition cursor-pointer shadow-lg">${escapeHtml(confirmText)}</button>
                    </div>
                </form>`;

            const input = overlay.querySelector(`#${inputId}`);
            const errEl = overlay.querySelector('[data-role="error"]');
            const cleanup = (val) => {
                document.removeEventListener('keydown', onKey);
                overlay.remove();
                if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
                resolve(val);
            };
            const onKey = (e) => {
                if (e.key === 'Escape') cleanup(null);
            };

            overlay.addEventListener('click', (e) => { if (e.target === overlay) cleanup(null); });
            overlay.querySelectorAll('[data-action="cancel"]').forEach(b => { b.onclick = () => cleanup(null); });
            overlay.querySelector('form').onsubmit = (e) => {
                e.preventDefault();
                const val = input.value.trim();
                if (required && !val) {
                    errEl.innerText = `${label} is required.`;
                    errEl.classList.remove('hidden');
                    input.focus();
                    return;
                }
                cleanup(val);
            };

            document.addEventListener('keydown', onKey);
            document.body.appendChild(overlay);
            input.focus();
            input.select();
        });
    }

    // -----------------------------------------------------------------------
    // Cinematic YouTube Trailer Modal (shared across Homepage & Movie Detail)
    // -----------------------------------------------------------------------
    function openTrailerModal(rawTrailerUrl, movieTitle = 'Movie Trailer') {
        const prevFocus = document.activeElement;
        const embedUrl = toYouTubeEmbed(rawTrailerUrl);

        // Remove any existing modal
        const existing = document.getElementById('cinehub-trailer-modal');
        if (existing) existing.remove();

        const overlay = document.createElement('div');
        overlay.id = 'cinehub-trailer-modal';
        overlay.className = 'fixed inset-0 z-[10070] flex items-center justify-center bg-black/90 backdrop-blur-md p-4 cine-modal-backdrop';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', `${movieTitle} Trailer`);

        const bodyHtml = embedUrl
            ? `<div class="relative w-full aspect-video bg-black rounded-2xl overflow-hidden border border-slate-800 shadow-2xl">
                   <iframe id="cinehub-trailer-iframe" src="${escapeHtml(embedUrl)}" title="${escapeHtml(movieTitle)} official trailer"
                           class="w-full h-full" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture" allowfullscreen></iframe>
               </div>`
            : `<div class="w-full aspect-video bg-slate-950 rounded-2xl border border-slate-800 flex flex-col items-center justify-center text-center p-6 space-y-3">
                   <div class="w-14 h-14 rounded-2xl bg-slate-900 border border-slate-700 text-slate-400 flex items-center justify-center text-2xl">
                       <i class="fa-solid fa-film" aria-hidden="true"></i>
                   </div>
                   <p class="text-sm font-black text-white">Trailer Unavailable</p>
                   <p class="text-xs text-slate-400 max-w-sm">No official playable trailer is currently available for ${escapeHtml(movieTitle)}.</p>
               </div>`;

        overlay.innerHTML = `
            <div class="cine-modal-panel max-w-4xl w-full space-y-3">
                <div class="flex items-center justify-between gap-4 px-1">
                    <div class="min-w-0">
                        <span class="text-[10px] font-black uppercase tracking-widest text-rose-500 block">Official Trailer</span>
                        <h3 class="text-base sm:text-lg font-black text-white truncate">${escapeHtml(movieTitle)}</h3>
                    </div>
                    <button type="button" data-action="close" aria-label="Close trailer"
                            class="w-10 h-10 rounded-full bg-slate-900/90 hover:bg-rose-600 border border-slate-700 text-white flex items-center justify-center transition cursor-pointer shrink-0">
                        <i class="fa-solid fa-xmark text-sm" aria-hidden="true"></i>
                    </button>
                </div>
                ${bodyHtml}
            </div>`;

        const close = () => {
            // Explicitly clear iframe src to halt video/audio immediately
            const iframe = overlay.querySelector('#cinehub-trailer-iframe');
            if (iframe) iframe.src = 'about:blank';
            document.removeEventListener('keydown', onKey);
            overlay.remove();
            if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
        };
        const onKey = (e) => { if (e.key === 'Escape') close(); };
        overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
        overlay.querySelector('[data-action="close"]').onclick = close;
        document.addEventListener('keydown', onKey);
        document.body.appendChild(overlay);
        overlay.querySelector('[data-action="close"]').focus();
    }

    // -----------------------------------------------------------------------
    // Responsive Mobile Navigation (Slide-Out Drawer + Fixed Bottom Bar)
    // -----------------------------------------------------------------------
    function _detectActiveNav() {
        const attr = document.body.dataset.activeNav;
        if (attr) return attr;
        const p = window.location.pathname;
        if (p.startsWith('/cinema')) return 'cinemas';
        if (p.startsWith('/rewards')) return 'rewards';
        if (p.startsWith('/booking-history') || p.startsWith('/digital-ticket')) return 'bookings';
        if (p.startsWith('/admin')) return 'admin';
        return 'movies';
    }

    function _renderDrawerAuth(user) {
        const el = document.getElementById('cinehub-drawer-auth');
        if (!el) return;
        if (!user) {
            el.innerHTML = `
                <a href="/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}"
                   class="w-full flex items-center justify-center gap-2 bg-rose-600 hover:bg-rose-500 text-white font-black py-3 rounded-xl text-xs transition">
                    <i class="fa-solid fa-right-to-bracket" aria-hidden="true"></i>
                    <span>Sign In / Register</span>
                </a>`;
            return;
        }
        const adminBtn = user.role === 'admin'
            ? `<a href="/admin" class="w-full flex items-center gap-2.5 px-3.5 py-2.5 rounded-xl bg-amber-500/10 border border-amber-500/30 text-amber-300 text-xs font-bold">
                   <i class="fa-solid fa-shield-halved" aria-hidden="true"></i><span>Admin Dashboard</span>
               </a>`
            : '';
        el.innerHTML = `
            <div class="space-y-2.5">
                <div class="flex items-center gap-3 p-3 rounded-2xl bg-slate-900/90 border border-slate-800">
                    <div class="w-9 h-9 rounded-xl bg-rose-600/20 border border-rose-500/30 text-rose-400 flex items-center justify-center font-black text-xs shrink-0">
                        ${escapeHtml((user.full_name || 'U')[0].toUpperCase())}
                    </div>
                    <div class="min-w-0">
                        <p class="text-xs font-bold text-white truncate">${escapeHtml(user.full_name)}</p>
                        <p class="text-[10px] text-slate-400 truncate">${escapeHtml(user.email)}</p>
                    </div>
                </div>
                ${adminBtn}
                <button type="button" onclick="CineHub.logout('/')"
                        class="w-full flex items-center justify-center gap-2 bg-slate-900 hover:bg-rose-950/60 border border-slate-800 hover:border-rose-700 text-slate-300 hover:text-rose-300 font-bold py-2.5 rounded-xl text-xs transition cursor-pointer">
                    <i class="fa-solid fa-right-from-bracket" aria-hidden="true"></i><span>Sign Out</span>
                </button>
            </div>`;
    }

    function openMobileDrawer() {
        const drawer = document.getElementById('cinehub-mobile-drawer');
        if (!drawer) return;
        activeDrawer = true;
        drawer.classList.remove('pointer-events-none', 'opacity-0');
        drawer.querySelector('[data-role="panel"]').classList.remove('translate-x-full');
        document.body.style.overflow = 'hidden';
        const btn = drawer.querySelector('[data-action="close"]');
        if (btn) btn.focus();
    }

    function closeMobileDrawer() {
        const drawer = document.getElementById('cinehub-mobile-drawer');
        if (!drawer) return;
        activeDrawer = false;
        drawer.classList.add('pointer-events-none', 'opacity-0');
        drawer.querySelector('[data-role="panel"]').classList.add('translate-x-full');
        document.body.style.overflow = '';
    }

    function initMobileNav(activeOverride) {
        if (document.body.dataset.noMobileNav === 'true') return;
        if (document.getElementById('cinehub-mobile-drawer')) return;

        const active = activeOverride || _detectActiveNav();
        document.body.classList.add('has-mobile-nav');

        const navItems = [
            { key: 'movies',   href: '/',                icon: 'fa-film',                 label: 'Movies' },
            { key: 'cinemas',  href: '/cinema-explorer', icon: 'fa-compass',              label: 'Cinemas' },
            { key: 'rewards',  href: '/rewards',         icon: 'fa-crown',                label: 'Rewards' },
            { key: 'bookings', href: '/booking-history', icon: 'fa-ticket',               label: 'My Bookings' },
        ];

        // Inject hamburger trigger inside first <header> if no explicit slot exists
        const header = document.querySelector('header');
        const customBtn = document.getElementById('mobile-menu-toggle');
        if (customBtn) {
            customBtn.onclick = openMobileDrawer;
        } else if (header) {
            const targetRow = header.querySelector('.flex.items-center.gap-4, .flex.items-center.gap-3, .flex.items-center.gap-2') || header;
            const burger = document.createElement('button');
            burger.type = 'button';
            burger.id = 'mobile-menu-toggle';
            burger.setAttribute('aria-label', 'Open navigation menu');
            burger.setAttribute('aria-controls', 'cinehub-mobile-drawer');
            burger.className = 'md:hidden w-9 h-9 rounded-xl bg-slate-900/90 border border-slate-800 hover:border-rose-500/50 text-slate-200 flex items-center justify-center transition cursor-pointer shrink-0';
            burger.innerHTML = '<i class="fa-solid fa-bars text-sm" aria-hidden="true"></i>';
            burger.onclick = openMobileDrawer;
            targetRow.appendChild(burger);
        }

        // Slide-out drawer
        const drawer = document.createElement('div');
        drawer.id = 'cinehub-mobile-drawer';
        drawer.className = 'fixed inset-0 z-[10040] md:hidden bg-black/70 backdrop-blur-sm opacity-0 pointer-events-none transition-opacity duration-200';
        drawer.setAttribute('role', 'dialog');
        drawer.setAttribute('aria-modal', 'true');
        drawer.setAttribute('aria-label', 'Navigation menu');
        drawer.innerHTML = `
            <aside data-role="panel" class="absolute right-0 top-0 bottom-0 w-72 max-w-[85vw] bg-[#030712] border-l border-slate-800 p-5 flex flex-col justify-between shadow-2xl transform translate-x-full transition-transform duration-250 ease-out">
                <div class="space-y-6">
                    <div class="flex items-center justify-between pb-4 border-b border-slate-800">
                        <a href="/" class="text-xl font-black tracking-tight text-white flex items-center gap-1">
                            <span class="text-rose-600">CINE</span>HUB
                        </a>
                        <button type="button" data-action="close" aria-label="Close navigation menu"
                                class="w-9 h-9 rounded-xl bg-slate-900 border border-slate-800 text-slate-300 hover:text-white flex items-center justify-center cursor-pointer">
                            <i class="fa-solid fa-xmark text-sm" aria-hidden="true"></i>
                        </button>
                    </div>
                    <nav class="space-y-1.5" aria-label="Mobile navigation">
                        ${navItems.map(n => {
                            const isActive = n.key === active;
                            return `<a href="${n.href}" ${isActive ? 'aria-current="page"' : ''}
                                class="flex items-center gap-3 px-4 py-3 rounded-xl text-sm font-bold transition ${isActive ? 'bg-rose-600/15 border border-rose-500/30 text-rose-400' : 'text-slate-300 hover:bg-slate-900 hover:text-white border border-transparent'}">
                                <i class="fa-solid ${n.icon} w-4 text-center" aria-hidden="true"></i>
                                <span>${n.label}</span>
                            </a>`;
                        }).join('')}
                    </nav>
                </div>
                <div id="cinehub-drawer-auth" class="pt-4 border-t border-slate-800"></div>
            </aside>`;
        drawer.addEventListener('click', (e) => { if (e.target === drawer) closeMobileDrawer(); });
        drawer.querySelector('[data-action="close"]').onclick = closeMobileDrawer;
        document.body.appendChild(drawer);

        // Fixed mobile bottom nav bar
        const bottomNav = document.createElement('nav');
        bottomNav.className = 'cine-bottom-nav fixed bottom-0 inset-x-0 z-[10030] md:hidden bg-[#030712]/95 backdrop-blur-xl border-t border-slate-800/90';
        bottomNav.setAttribute('aria-label', 'Bottom navigation');
        bottomNav.innerHTML = `
            <div class="grid grid-cols-4 h-16">
                ${navItems.map(n => {
                    const isActive = n.key === active;
                    const shortLabel = n.key === 'bookings' ? 'Bookings' : n.label;
                    return `<a href="${n.href}" ${isActive ? 'aria-current="page"' : ''}
                        class="flex flex-col items-center justify-center gap-1 text-[10px] font-bold transition relative ${isActive ? 'text-rose-500' : 'text-slate-400 hover:text-slate-200'}">
                        ${isActive ? '<span class="absolute top-0 inset-x-4 h-0.5 bg-rose-500 rounded-b-full"></span>' : ''}
                        <i class="fa-solid ${n.icon} text-sm" aria-hidden="true"></i>
                        <span>${shortLabel}</span>
                    </a>`;
                }).join('')}
            </div>`;
        document.body.appendChild(bottomNav);

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && activeDrawer) closeMobileDrawer();
        });

        _renderDrawerAuth(cachedUser);
    }

    function formatDateChip(isoDate) {
        if (!isoDate) return { day: 'SHOW', label: 'TBA' };
        const parts = isoDate.split('-').map(Number);
        if (parts.length !== 3) return { day: 'DATE', label: isoDate };
        const d = new Date(parts[0], parts[1] - 1, parts[2]);
        const today = new Date();
        today.setHours(0, 0, 0, 0);
        const tomorrow = new Date(today);
        tomorrow.setDate(today.getDate() + 1);
        const dayNames = ['SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT'];
        const monNames = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'];
        let day = dayNames[d.getDay()];
        if (d.getTime() === today.getTime()) day = 'TODAY';
        else if (d.getTime() === tomorrow.getTime()) day = 'TMRW';
        const dd = String(d.getDate()).padStart(2, '0');
        return { day, label: `${monNames[d.getMonth()]} ${dd}` };
    }

    function formatCountdown(msRemaining) {
        const secs = Math.max(0, Math.floor(msRemaining / 1000));
        const m = String(Math.floor(secs / 60)).padStart(2, '0');
        const s = String(secs % 60).padStart(2, '0');
        return `${m}:${s}`;
    }

    async function hydrateAuthNav(containerId = 'auth-nav-slot') {
        initMobileNav();
        const user = await getCurrentUser();
        _renderDrawerAuth(user);

        const slot = document.getElementById(containerId);
        if (!slot) return user;
        if (!user) {
            slot.innerHTML = `
                <a href="/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}"
                   class="bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-100 px-3.5 py-2 rounded-xl text-xs font-bold transition whitespace-nowrap">
                    Sign In
                </a>`;
            return null;
        }
        const firstName = escapeHtml((user.full_name || 'User').split(' ')[0]);
        const adminLink = user.role === 'admin'
            ? `<a href="/admin" class="hidden sm:inline-flex items-center text-amber-400 hover:text-amber-300 text-xs font-bold px-2.5 py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/30 whitespace-nowrap"><i class="fa-solid fa-shield-halved mr-1" aria-hidden="true"></i>Admin</a>`
            : '';
        slot.innerHTML = `
            <div class="flex items-center gap-2">
                ${adminLink}
                <a href="/rewards" class="hidden sm:inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-slate-900 border border-slate-800 text-xs font-bold text-slate-200 hover:border-rose-500/50 transition whitespace-nowrap">
                    <i class="fa-solid fa-user text-rose-500 text-[10px]" aria-hidden="true"></i>
                    <span>${firstName}</span>
                </a>
                <button type="button" onclick="CineHub.logout('/')"
                        title="Sign Out" aria-label="Sign out"
                        class="hidden md:inline-flex items-center justify-center px-3 py-2 rounded-xl bg-slate-900 hover:bg-rose-950/60 border border-slate-800 hover:border-rose-700 text-xs font-bold text-slate-400 hover:text-rose-300 transition cursor-pointer whitespace-nowrap">
                    <i class="fa-solid fa-right-from-bracket" aria-hidden="true"></i>
                </button>
            </div>`;
        return user;
    }

    return {
        api,
        escapeHtml,
        safeUrl,
        toYouTubeEmbed,
        getCurrentUser,
        logout,
        redirectToLogin,
        toast,
        confirmModal,
        promptModal,
        openTrailerModal,
        initMobileNav,
        openMobileDrawer,
        closeMobileDrawer,
        formatDateChip,
        formatCountdown,
        hydrateAuthNav,
    };
})();
