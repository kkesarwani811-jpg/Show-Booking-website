/* Shared CineHub frontend helpers — centralized API, Auth, Toasts, Escaping */
window.CineHub = (function () {
    const API_BASE = ''; // Same-origin Flask backend (no hardcoded host/port)

    function escapeHtml(str) {
        return String(str ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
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
                localStorage.setItem('currentUser', JSON.stringify(data.user));
                return data.user;
            }
        } catch (_) {
            localStorage.removeItem('currentUser');
        }
        return null;
    }

    async function logout(redirectTo = '/') {
        try { await api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
        localStorage.removeItem('currentUser');
        toast('Signed out successfully.', 'info');
        if (redirectTo) setTimeout(() => { window.location.href = redirectTo; }, 350);
    }

    function redirectToLogin(nextUrl) {
        const next = nextUrl || (window.location.pathname + window.location.search);
        window.location.href = `/login?next=${encodeURIComponent(next)}`;
    }

    function ensureToastContainer() {
        let el = document.getElementById('cinehub-toast-container');
        if (!el) {
            el = document.createElement('div');
            el.id = 'cinehub-toast-container';
            el.className = 'fixed bottom-5 right-5 z-[9999] flex flex-col gap-2.5 max-w-sm w-[calc(100%-2.5rem)] pointer-events-none';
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
        item.className = `pointer-events-auto border backdrop-blur-xl rounded-2xl px-4 py-3 shadow-2xl flex items-start gap-3 text-xs font-semibold transition-all duration-300 translate-y-2 opacity-0 ${styles[type] || styles.info}`;
        item.innerHTML = `
            <i class="fa-solid ${icons[type] || icons.info} mt-0.5 shrink-0"></i>
            <span class="flex-1 leading-relaxed">${escapeHtml(message)}</span>
            <button type="button" aria-label="Dismiss" class="text-slate-400 hover:text-white transition"><i class="fa-solid fa-xmark"></i></button>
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
        const slot = document.getElementById(containerId);
        if (!slot) return null;
        const user = await getCurrentUser();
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
            ? `<a href="/admin" class="text-amber-400 hover:text-amber-300 text-xs font-bold px-2.5 py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/30 whitespace-nowrap"><i class="fa-solid fa-shield-halved mr-1"></i>Admin</a>`
            : '';
        slot.innerHTML = `
            <div class="flex items-center gap-2">
                ${adminLink}
                <a href="/rewards" class="hidden sm:inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-slate-900 border border-slate-800 text-xs font-bold text-slate-200 hover:border-rose-500/50 transition whitespace-nowrap">
                    <i class="fa-solid fa-user text-rose-500 text-[10px]"></i>
                    <span>${firstName}</span>
                </a>
                <button type="button" onclick="CineHub.logout('/')"
                        title="Sign Out"
                        class="px-3 py-2 rounded-xl bg-slate-900 hover:bg-rose-950/60 border border-slate-800 hover:border-rose-700 text-xs font-bold text-slate-400 hover:text-rose-300 transition cursor-pointer whitespace-nowrap">
                    <i class="fa-solid fa-right-from-bracket"></i>
                </button>
            </div>`;
        return user;
    }

    return {
        api,
        escapeHtml,
        getCurrentUser,
        logout,
        redirectToLogin,
        toast,
        formatDateChip,
        formatCountdown,
        hydrateAuthNav,
    };
})();
