(function () {
    const token = document.body.dataset.shareToken || '';
    const MAX_RECENT_SHARE_EMAILS = 30;
    let isInitialized = false;
    let currentFolder = 'inbox';
    let currentEmails = [];
    let isLoading = false;
    let currentMethod = 'graph';
    let selectedEmailId = null;
    let currentEmailDetail = null;
    let listRequestSeq = 0;
    let detailRequestSeq = 0;
    const emailDetailCache = new Map();
    const detailIframeResources = { timers: [], observer: null, resizeObserver: null };
    const fullscreenIframeResources = { timers: [], observer: null, resizeObserver: null };

    // --- Inline SVG Icons (Zero External CDN) ---
    const ICONS = {
        check: '<svg class="toast-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>',
        paperclip: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48"></path></svg>',
        mailOpen: '<svg class="empty-icon" width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4" width="20" height="16" rx="2"></rect><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"></path></svg>',
        alert: '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>',
        fullscreen: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"></path></svg>',
        file: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"></path><polyline points="14 2 14 8 20 8"></polyline></svg>',
        image: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect><circle cx="8.5" cy="8.5" r="1.5"></circle><polyline points="21 15 16 10 5 21"></polyline></svg>',
        archive: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="21 8 21 21 3 21 3 8"></polyline><rect x="1" y="3" width="22" height="5"></rect><line x1="10" y1="12" x2="14" y2="12"></line></svg>'
    };

    function escapeHtml(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function cleanupIframeResources(resources) {
        (resources.timers || []).forEach(timerId => window.clearTimeout(timerId));
        resources.timers = [];
        if (resources.observer) {
            resources.observer.disconnect();
            resources.observer = null;
        }
        if (resources.resizeObserver) {
            resources.resizeObserver.disconnect();
            resources.resizeObserver = null;
        }
    }

    // --- OTP Extraction (Aligned with Main Workbench) ---
    function stripHtmlForOtp(rawText) {
        let text = String(rawText || '');
        if (!text) return '';
        if (text.includes('<')) {
            text = text
                .replace(/<head[\s\S]*?<\/head>/gi, '\n')
                .replace(/<style[\s\S]*?<\/style>/gi, '\n')
                .replace(/<script[\s\S]*?<\/script>/gi, '\n')
                .replace(/<!--[\s\S]*?-->/g, ' ')
                .replace(/<(?:br\s*\/?|\/(?:p|div|tr|td|th|li|h[1-6]|section|article|blockquote))>/gi, '\n')
                .replace(/<[^>]+>/g, ' ');
        }
        return text
            .replace(/&nbsp;/gi, ' ')
            .replace(/&amp;/gi, '&')
            .replace(/&lt;/gi, '<')
            .replace(/&gt;/gi, '>')
            .replace(/&quot;/gi, '"')
            .replace(/&#(?:39|x27);/gi, "'")
            .replace(/https?:\/\/[^\s"'<>]+/gi, ' ')
            .replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z]{2,}/gi, ' ')
            .replace(/\r\n?/g, '\n')
            .replace(/[ \t\f\v]+/g, ' ')
            .replace(/\n[ \t]+/g, '\n')
            .replace(/\n{3,}/g, '\n\n')
            .trim();
    }

    function normalizeOtpToken(raw) {
        const trimmed = String(raw || '').trim();
        if (/^\d{3}[-\s]\d{3}$/.test(trimmed) || /^\d{4}[-\s]\d{4}$/.test(trimmed)) {
            return trimmed.replace(/[-\s]/g, '');
        }
        if (/^G-(\d{6})$/i.test(trimmed)) {
            return trimmed.slice(2);
        }
        return trimmed;
    }

    function isLikelyOtpCandidate(rawCode, textBefore = '', textAfter = '') {
        const tokenVal = normalizeOtpToken(rawCode);
        if (!/^[A-Za-z0-9]{4,8}$/.test(tokenVal)) return false;
        const digitCount = (tokenVal.match(/\d/g) || []).length;
        const letterCount = (tokenVal.match(/[A-Za-z]/g) || []).length;
        if (letterCount === 0) {
            if (digitCount < 4) return false;
        } else {
            if (tokenVal.length < 5) return false;
            const isHexSix = /^[0-9a-fA-F]{6,8}$/.test(tokenVal);
            if (digitCount < (isHexSix ? 2 : 3)) return false;
            if (/^v\d+$/i.test(tokenVal)) return false;
        }
        if (/^(19|20)\d{2}$/.test(tokenVal)) return false;
        if (/[#$¥€£@/.]$/.test(textBefore)) return false;
        if (/\d[-/:]\s*$/.test(textBefore)) return false;
        if (/^[-/:]\d/.test(textAfter)) return false;
        if (/^\s*(?:分钟|分|秒钟|秒|小时|时|天|日|周|个月|月|年|元|块|美元|人民币|min(?:ute)?s?|sec(?:ond)?s?|hr?s?|hours?|days?|weeks?|months?|years?|px|em|rem|pt|%|mb|kb|gb|tb|usd|eur|cny|rmb)\b/i.test(textAfter)) {
            return false;
        }
        return true;
    }

    function findOtpInWindow(text, { digitsOnly = false } = {}) {
        if (!text) return '';
        const pattern = digitsOnly
            ? /(?<![A-Za-z0-9])(G-\d{6}|\d{3}[-\s]\d{3}|\d{4}[-\s]\d{4}|\d{4,8})(?![A-Za-z0-9])/gi
            : /(?<![A-Za-z0-9])(G-\d{6}|\d{3}[-\s]\d{3}|\d{4}[-\s]\d{4}|(?=(?:[A-Za-z0-9]*\d){2,})[A-Za-z0-9]{4,8})(?![A-Za-z0-9])/gi;
        let match;
        while ((match = pattern.exec(text)) !== null) {
            const raw = match[1];
            const before = text.slice(Math.max(0, match.index - 12), match.index);
            const after = text.slice(match.index + raw.length, match.index + raw.length + 24);
            if (isLikelyOtpCandidate(raw, before, after)) {
                return normalizeOtpToken(raw);
            }
        }
        return '';
    }

    function extractVerificationCode(subject = '', bodyText = '') {
        const cleanSubject = stripHtmlForOtp(subject).replace(/\n+/g, ' ').trim();
        const cleanBody = stripHtmlForOtp(bodyText);
        const combined = `${cleanSubject}\n${cleanBody}`.trim();
        if (!combined) return '';

        const otpKeywordRegex = /(?:验证码|校验码|动态码|安全码|确认码|一次性密码|登录码|激活码|认证码|口令|verification\s*code|security\s*code|passcode|one[- ]time\s*(?:code|password|passcode)|otp|pin\s*code|confirmation\s*code|login\s*code|auth(?:entication)?\s*code|sign[- ]in\s*code|verify\s*code|access\s*code)/gi;
        let kwMatch;
        while ((kwMatch = otpKeywordRegex.exec(combined)) !== null) {
            const start = kwMatch.index + kwMatch[0].length;
            const windowText = combined.slice(start, start + 110);
            const sentenceBreak = windowText.search(/[.。!?！？]\s+(?=[A-Za-z\u4e00-\u9fa5])/);
            if (sentenceBreak > 0) {
                const hitBeforeBreak = findOtpInWindow(windowText.slice(0, sentenceBreak));
                if (hitBeforeBreak) return hitBeforeBreak;
            }
            const hit = findOtpInWindow(windowText);
            if (hit) return hit;
        }

        const flatCombined = combined.replace(/\s+/g, ' ');
        const afterKeywordRegex = /(?<![A-Za-z0-9])(G-\d{6}|\d{3}[-\s]\d{3}|\d{4}[-\s]\d{4}|(?=(?:[A-Za-z0-9]*\d){2,})[A-Za-z0-9]{4,8})(?![A-Za-z0-9])[^.\n]{0,36}(?:is\s+your\s+(?:temporary\s+)?(?:verification|security|login|sign[- ]in|confirmation|one[- ]time)?\s*(?:code|passcode|otp)|为您的验证码|是您的验证码|用于验证|验证码)/gi;
        let afterMatch;
        while ((afterMatch = afterKeywordRegex.exec(flatCombined)) !== null) {
            const raw = afterMatch[1];
            const before = flatCombined.slice(Math.max(0, afterMatch.index - 12), afterMatch.index);
            const after = flatCombined.slice(afterMatch.index + raw.length, afterMatch.index + raw.length + 24);
            if (isLikelyOtpCandidate(raw, before, after)) {
                return normalizeOtpToken(raw);
            }
        }

        const hasOtpIntent = /(?:验证码|校验码|动态码|安全码|确认码|一次性密码|verification\s*code|security\s*code|passcode|one[- ]time|otp|login\s*code|sign[- ]in\s*code|confirmation\s*code|auth(?:entication)?\s*code|verify\s+your\s+(?:email|account|identity)|confirm\s+your\s+(?:email|account|sign[- ]in))/i.test(combined);
        if (hasOtpIntent) {
            const subjectHit = findOtpInWindow(cleanSubject, { digitsOnly: true });
            if (subjectHit) return subjectHit;
            const lines = cleanBody.split('\n');
            for (const line of lines) {
                const trimmedLine = line.trim();
                if (/^(?:G-\d{6}|\d{3}[-\s]\d{3}|\d{4}[-\s]\d{4}|\d{4,8})$/.test(trimmedLine) && isLikelyOtpCandidate(trimmedLine)) {
                    return normalizeOtpToken(trimmedLine);
                }
            }
            const bodyHit = findOtpInWindow(cleanBody.slice(0, 320), { digitsOnly: true });
            if (bodyHit) return bodyHit;
        }
        return '';
    }

    function formatOtpDisplay(code) {
        const clean = String(code || '').trim();
        if (/^\d{6}$/.test(clean)) {
            return `${clean.slice(0, 3)} ${clean.slice(3)}`;
        }
        return clean;
    }

    // --- Status & Overlay Helpers ---
    function formatExpiryLabel(statusData) {
        if (!statusData) return '';
        if (statusData.never_expires) return '永久有效';
        const raw = String(statusData.expires_at || '').trim();
        if (!raw) return '';
        const iso = raw.includes('T') ? raw : raw.replace(' ', 'T') + 'Z';
        const dt = new Date(iso);
        if (Number.isNaN(dt.getTime())) return '';
        const pad = n => String(n).padStart(2, '0');
        return `至 ${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
    }

    function setStatus(statusText, statusCode, expiryLabel = '') {
        const statusPill = document.getElementById('shareStatusPill');
        const statusSpan = document.getElementById('shareStatusText');
        const expirySpan = document.getElementById('shareExpiryText');
        if (statusSpan) statusSpan.textContent = statusText;
        if (expirySpan) {
            expirySpan.textContent = expiryLabel;
            expirySpan.hidden = !expiryLabel;
        }
        if (statusPill) {
            statusPill.className = 'status-indicator ' + (statusCode || 'invalid');
        }
    }

    function showInvalid(message, statusCode = 'invalid') {
        const appBody = document.getElementById('appBody');
        if (appBody) appBody.style.display = 'none';

        const invalid = document.getElementById('shareInvalidState');
        const title = document.getElementById('shareInvalidTitle');
        const desc = document.getElementById('shareInvalidDesc');
        const labelMap = {
            expired: { status: '已过期', desc: '该共享链接已超过有效期，请联系分享者重新生成有效链接。' },
            revoked: { status: '已取消', desc: '该共享链接已被分享者手动撤销，无法继续访问。' },
            invalid: { status: '链接失效', desc: '该分享链接无效或对应邮箱账号已移除，请核对链接是否完整。' }
        };
        const info = labelMap[statusCode] || labelMap.invalid;
        if (title) title.textContent = message || '分享链接不可用';
        if (desc) desc.textContent = info.desc;
        if (invalid) invalid.hidden = false;

        setStatus(info.status, statusCode, '');
    }

    function showContent(statusData) {
        const invalid = document.getElementById('shareInvalidState');
        if (invalid) invalid.hidden = true;

        const appBody = document.getElementById('appBody');
        if (appBody) appBody.style.display = 'flex';

        setStatus('连接有效', 'active', formatExpiryLabel(statusData));
    }

    async function requestJson(url) {
        const response = await fetch(url, { cache: 'no-store' });
        let data = {};
        try {
            data = await response.json();
        } catch (e) {
            data = { success: false, error: `服务响应异常 (${response.status})` };
        }
        if (!response.ok || data.success === false) {
            const errMsg = typeof data.error === 'string'
                ? data.error
                : (data.error?.message || '请求失败');
            const err = new Error(errMsg);
            err.statusCode = data.status || (response.status === 404 ? 'invalid' : 'error');
            err.httpStatus = response.status;
            throw err;
        }
        return data;
    }

    // --- Formatting Helpers ---
    function normalizeMailMethod(rawMethod, emailItem = null) {
        const idMode = String(emailItem?.id_mode || emailItem?.idMode || '').trim().toLowerCase();
        if (idMode === 'graph') return 'graph';
        if (idMode === 'uid' || idMode === 'sequence') return 'imap';
        if (idMode === 'uidl' || idMode === 'number') return 'pop3';

        const text = String(rawMethod || '').trim().toLowerCase();
        if (text.includes('graph')) return 'graph';
        if (text.includes('pop3')) return 'pop3';
        if (text.includes('imap')) return 'imap';
        return 'graph';
    }

    function getAvatarColor(str) {
        let hash = 0;
        const stringVal = String(str || 'U');
        for (let i = 0; i < stringVal.length; i += 1) {
            hash = stringVal.charCodeAt(i) + ((hash << 5) - hash);
        }
        const hue = Math.abs(hash) % 360;
        return `hsl(${hue}, 62%, 44%)`;
    }

    function getInitials(str) {
        const name = String(str || '').trim();
        if (!name) return '?';
        if (name.includes('@') && !name.includes('<')) {
            return name.charAt(0).toUpperCase();
        }
        let cleanName = name;
        const emailMatch = name.match(/^(.*?)\s*<.*?>/);
        if (emailMatch && emailMatch[1]) {
            cleanName = emailMatch[1].trim();
        }
        cleanName = cleanName.replace(/['"“”]/g, '');
        if (!cleanName) return '?';
        if (/^[\u4e00-\u9fa5]+$/.test(cleanName)) {
            return cleanName.length > 2 ? cleanName.slice(-2) : cleanName;
        }
        const parts = cleanName.split(/\s+/).filter(Boolean);
        if (parts.length > 1) {
            return (parts[0].charAt(0) + parts[parts.length - 1].charAt(0)).toUpperCase();
        }
        return cleanName.slice(0, 2).toUpperCase();
    }

    function cleanSenderName(str) {
        const name = String(str || '').trim();
        const emailMatch = name.match(/^(.*?)\s*<.*?>/);
        if (emailMatch && emailMatch[1]) {
            return emailMatch[1].replace(/['"“”]/g, '').trim();
        }
        return name || '未知发件人';
    }

    function formatDate(dateStr) {
        if (!dateStr) return '';
        try {
            const date = new Date(dateStr);
            if (Number.isNaN(date.getTime())) return String(dateStr);
            const now = new Date();
            const pad = n => String(n).padStart(2, '0');
            const hours = pad(date.getHours());
            const minutes = pad(date.getMinutes());

            if (date.toDateString() === now.toDateString()) {
                return `今天 ${hours}:${minutes}`;
            }
            const yesterday = new Date(now);
            yesterday.setDate(now.getDate() - 1);
            if (date.toDateString() === yesterday.toDateString()) {
                return `昨天 ${hours}:${minutes}`;
            }
            if (date.getFullYear() === now.getFullYear()) {
                return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hours}:${minutes}`;
            }
            return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
        } catch (e) {
            return String(dateStr);
        }
    }

    function formatBytes(bytes) {
        const num = Number(bytes) || 0;
        if (num <= 0) return '';
        const sizes = ['B', 'KB', 'MB', 'GB'];
        const i = Math.min(Math.floor(Math.log(num) / Math.log(1024)), sizes.length - 1);
        return `${parseFloat((num / Math.pow(1024, i)).toFixed(1))} ${sizes[i]}`;
    }

    function getAttachmentIconSvg(filename) {
        const ext = String(filename || '').split('.').pop().toLowerCase();
        if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg'].includes(ext)) return ICONS.image;
        if (['zip', 'rar', '7z', 'tar', 'gz'].includes(ext)) return ICONS.archive;
        return ICONS.file;
    }

    // --- Clipboard & Toast ---
    function showToast(message) {
        let toast = document.getElementById('shareToast');
        if (!toast) {
            toast = document.createElement('div');
            toast.id = 'shareToast';
            toast.className = 'toast-notification';
            toast.innerHTML = `${ICONS.check}<span class="toast-message"></span>`;
            document.body.appendChild(toast);
        }
        const msgEl = toast.querySelector('.toast-message');
        if (msgEl) msgEl.textContent = message;
        toast.classList.add('show');
        if (toast.timeoutId) {
            clearTimeout(toast.timeoutId);
        }
        toast.timeoutId = setTimeout(() => {
            toast.classList.remove('show');
        }, 2000);
    }

    function copyText(text, successMessage) {
        const value = String(text || '').trim();
        if (!value) return;
        const fallback = () => {
            const ta = document.createElement('textarea');
            ta.value = value;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.focus();
            ta.select();
            try {
                document.execCommand('copy');
                showToast(successMessage);
            } catch (err) {
                console.error('Copy failed:', err);
            }
            document.body.removeChild(ta);
        };
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            navigator.clipboard.writeText(value)
                .then(() => showToast(successMessage))
                .catch(fallback);
        } else {
            fallback();
        }
    }

    // --- Folder Count & List Summary ---
    function updateFolderCountBadge(folder, count) {
        const targetId = folder === 'junkemail' ? 'junkCount' : 'inboxCount';
        const badge = document.getElementById(targetId);
        if (!badge) return;
        const num = Number(count) || 0;
        if (num > 0) {
            badge.textContent = String(num);
            badge.hidden = false;
        } else {
            badge.textContent = '';
            badge.hidden = true;
        }
    }

    function updateListSummary(activeCount, totalCount, isSearching) {
        const summary = document.getElementById('shareListSummary');
        if (!summary) return;
        if (isLoading) {
            summary.textContent = '正在同步最新邮件...';
            return;
        }
        if (isSearching) {
            summary.textContent = `筛选命中 ${activeCount} / ${totalCount} 封`;
            return;
        }
        summary.textContent = totalCount > 0
            ? `已加载最新 ${totalCount} 封（上限 ${MAX_RECENT_SHARE_EMAILS} 封）`
            : '当前文件夹暂无邮件';
    }

    // --- Filtering ---
    function getActiveEmails() {
        const searchInput = document.getElementById('emailSearchInput');
        const query = searchInput ? searchInput.value.trim().toLowerCase() : '';
        if (!query) return currentEmails;
        return currentEmails.filter(email => {
            const otp = extractVerificationCode(email.subject, email.body_preview || '');
            return (email.subject || '').toLowerCase().includes(query) ||
                (email.from || '').toLowerCase().includes(query) ||
                (email.body_preview || '').toLowerCase().includes(query) ||
                (otp && otp.toLowerCase().includes(query));
        });
    }

    // --- OTP Banner Slot ---
    function clearOtpBannerSlot() {
        const slot = document.getElementById('shareOtpBannerSlot');
        if (slot) {
            slot.innerHTML = '';
            slot.hidden = true;
        }
    }

    function renderOtpBannerSlot(email) {
        const slot = document.getElementById('shareOtpBannerSlot');
        if (!slot) return;
        const code = extractVerificationCode(email?.subject || '', email?.body || email?.body_preview || '');
        if (!code) {
            clearOtpBannerSlot();
            return;
        }
        const sender = cleanSenderName(email?.from || '');
        slot.innerHTML = `
            <div class="share-otp-banner">
                <div class="share-otp-banner__info">
                    <span class="share-otp-banner__label">● 已识别一次性验证码${sender ? ` · 来自 ${escapeHtml(sender)}` : ''}</span>
                    <span class="share-otp-banner__code">${escapeHtml(formatOtpDisplay(code))}</span>
                </div>
                <button type="button" class="share-otp-banner__btn" data-copy-otp="${escapeHtml(code)}">一键复制验证码</button>
            </div>
        `;
        slot.hidden = false;
    }

    // --- List Rendering ---
    function renderListLoading() {
        const list = document.getElementById('shareEmailList');
        if (list) {
            list.innerHTML = `
                <div class="list-skeleton">
                    <div class="skeleton-item"></div>
                    <div class="skeleton-item"></div>
                    <div class="skeleton-item"></div>
                    <div class="skeleton-item"></div>
                </div>
            `;
        }
    }

    function renderListError(message) {
        const list = document.getElementById('shareEmailList');
        if (list) {
            list.innerHTML = `
                <div class="empty-state">
                    <div class="empty-icon-wrapper is-danger">${ICONS.alert}</div>
                    <h3>加载邮件失败</h3>
                    <p>${escapeHtml(message)}</p>
                    <button type="button" class="empty-retry-btn" data-action="retry-list">重新加载</button>
                </div>
            `;
        }
    }

    function renderDetailEmpty(title = '选择一封邮件开始阅读', desc = '点击左侧列表中的邮件即可查看正文、验证码与附件信息。') {
        cleanupIframeResources(detailIframeResources);
        clearOtpBannerSlot();
        currentEmailDetail = null;
        const detailPanel = document.getElementById('shareEmailDetail');
        if (detailPanel) {
            detailPanel.innerHTML = `
                <div class="empty-state">
                    <div class="empty-icon-wrapper">${ICONS.mailOpen}</div>
                    <h3>${escapeHtml(title)}</h3>
                    <p>${escapeHtml(desc)}</p>
                </div>
            `;
        }
    }

    function renderEmailList() {
        const list = document.getElementById('shareEmailList');
        if (!list) return;
        const activeEmails = getActiveEmails();
        const searchInput = document.getElementById('emailSearchInput');
        const isSearching = Boolean(searchInput && searchInput.value.trim() !== '');

        updateListSummary(activeEmails.length, currentEmails.length, isSearching);

        if (!activeEmails.length) {
            list.innerHTML = `
                <div class="empty-state">
                    <div class="empty-icon-wrapper">${ICONS.mailOpen}</div>
                    <h3>${isSearching ? '未找到相关邮件' : '暂无邮件'}</h3>
                    <p>${isSearching ? '请尝试更换关键词，或清空搜索查看全部邮件' : '当前文件夹暂时没有收到邮件'}</p>
                </div>
            `;
            return;
        }

        list.innerHTML = activeEmails.map((email) => {
            const isSelected = String(selectedEmailId || '') === String(email.id || '');
            const initials = getInitials(email.from);
            const color = getAvatarColor(email.from);
            const senderName = cleanSenderName(email.from);
            const isUnread = email.is_read === false;
            const otpCode = extractVerificationCode(email.subject, email.body_preview || '');
            const previewText = String(email.body_preview || '').trim() || '点击查看邮件详情';

            return `
                <div class="email-item-btn ${isUnread ? 'unread' : ''} ${isSelected ? 'active' : ''}"
                     role="button"
                     tabindex="0"
                     data-id="${escapeHtml(email.id)}">
                    <div class="email-item-avatar" style="background-color: ${color}">
                        ${escapeHtml(initials)}
                    </div>
                    <div class="email-item-content">
                        <div class="email-item-header">
                            <span class="email-item-sender-wrap">
                                ${isUnread ? '<span class="email-unread-dot" title="未读" aria-label="未读"></span>' : ''}
                                <span class="email-item-sender" title="${escapeHtml(email.from || '')}">${escapeHtml(senderName)}</span>
                            </span>
                            <span class="email-item-date">${escapeHtml(formatDate(email.date))}</span>
                        </div>
                        <div class="email-item-subject" title="${escapeHtml(email.subject || '无主题')}">${escapeHtml(email.subject || '无主题')}</div>
                        <div class="email-item-body">${escapeHtml(previewText)}</div>
                        ${(otpCode || email.has_attachments) ? `
                            <div class="email-item-footer-row">
                                ${otpCode ? `
                                    <button type="button" class="email-otp-pill" data-copy-otp="${escapeHtml(otpCode)}" title="点击复制验证码 ${escapeHtml(otpCode)}">
                                        <code>${escapeHtml(otpCode)}</code>
                                        <span>复制</span>
                                    </button>
                                ` : ''}
                                ${email.has_attachments ? `
                                    <span class="email-item-attach-tag">
                                        ${ICONS.paperclip}
                                        <span>附件</span>
                                    </span>
                                ` : ''}
                            </div>
                        ` : ''}
                    </div>
                </div>
            `;
        }).join('');
    }

    function setRefreshLoading(loading) {
        const refreshBtn = document.getElementById('shareRefreshBtn');
        if (!refreshBtn) return;
        refreshBtn.disabled = loading;
        refreshBtn.classList.toggle('is-loading', loading);
        refreshBtn.setAttribute('aria-busy', loading ? 'true' : 'false');
    }

    async function loadEmails({ force = false, showSuccessToast = false } = {}) {
        const mySeq = ++listRequestSeq;
        isLoading = true;
        setRefreshLoading(true);
        if (force) {
            emailDetailCache.clear();
        }
        currentEmails = [];
        selectedEmailId = null;
        renderListLoading();
        updateListSummary(0, 0, false);

        const params = new URLSearchParams({
            folder: currentFolder,
            skip: '0',
            top: String(MAX_RECENT_SHARE_EMAILS)
        });

        try {
            const data = await requestJson(`/api/share/email/${encodeURIComponent(token)}/emails?${params.toString()}`);
            if (mySeq !== listRequestSeq) return;

            const items = (Array.isArray(data.emails) ? data.emails : []).slice(0, MAX_RECENT_SHARE_EMAILS);
            currentMethod = normalizeMailMethod(data.request_method || data.remote_method || data.method || currentMethod);
            currentEmails = items;

            const methodTag = document.getElementById('shareMethodTag');
            if (methodTag) {
                const label = String(data.method || '').trim();
                methodTag.textContent = label;
                methodTag.hidden = !label;
            }
            updateFolderCountBadge(currentFolder, currentEmails.length);

            isLoading = false;
            renderEmailList();

            if (currentEmails.length === 0) {
                renderDetailEmpty('当前文件夹暂无邮件', '切换其他文件夹或点击右上角刷新按钮同步最新邮件。');
            } else if (window.innerWidth > 768) {
                void selectEmail(currentEmails[0].id);
            } else {
                renderDetailEmpty();
            }

            if (showSuccessToast) {
                showToast(`已刷新，共 ${currentEmails.length} 封最新邮件`);
            }
        } catch (error) {
            if (mySeq !== listRequestSeq) return;
            isLoading = false;
            if (error.httpStatus === 404 && ['expired', 'revoked', 'invalid'].includes(error.statusCode)) {
                showInvalid(error.message, error.statusCode);
                return;
            }
            updateListSummary(0, 0, false);
            renderListError(error.message);
            renderDetailEmpty('暂时无法获取邮件', error.message);
        } finally {
            if (mySeq === listRequestSeq) {
                isLoading = false;
                setRefreshLoading(false);
            }
        }
    }

    // --- Detail Fetch, Sanitization & Adaptive Iframe ---
    function getDetailCacheKey(email) {
        const folder = String(email?.folder || currentFolder || 'inbox').toLowerCase();
        const idMode = String(email?.id_mode || email?.idMode || '').toLowerCase();
        return `${folder}|${idMode}|${String(email?.id || '')}`;
    }

    function buildDetailUrl(email) {
        const params = new URLSearchParams({
            method: normalizeMailMethod(currentMethod, email),
            folder: email.folder || currentFolder
        });
        if (email.id_mode) {
            params.set('id_mode', email.id_mode);
        }
        return `/api/share/email/${encodeURIComponent(token)}/email/${encodeURIComponent(email.id)}?${params.toString()}`;
    }

    function sanitizeShareInlineCss(rawStyle) {
        const cleaned = String(rawStyle || '').replace(/\/\*[\s\S]*?\*\//g, '');
        if (!cleaned.trim()) return '';
        const safeDeclarations = [];
        cleaned.split(';').forEach((decl) => {
            const trimmed = decl.trim();
            if (!trimmed) return;
            const colonIdx = trimmed.indexOf(':');
            if (colonIdx <= 0) return;
            const prop = trimmed.slice(0, colonIdx).trim().toLowerCase();
            const val = trimmed.slice(colonIdx + 1).trim();
            if (!prop || !val || !/^[a-z-]+$/.test(prop)) return;
            if (/(?:url|expression|image-set)\s*\(|@import|-moz-binding|behavior\s*:|javascript\s*:|vbscript\s*:|data\s*:/i.test(val)) {
                return;
            }
            if (prop === 'position' && /^(?:fixed|sticky)\b/i.test(val)) return;
            if (prop === 'behavior' || prop === '-moz-binding') return;
            safeDeclarations.push(`${prop}: ${val}`);
        });
        return safeDeclarations.join('; ');
    }

    function buildSanitizedEmailDocument(rawHtml) {
        let sanitizedBody;
        if (window.DOMPurify && typeof window.DOMPurify.sanitize === 'function') {
            const safeDataImageRe = /^data:image\/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/=\s]+$/i;
            const safeHttpUrlRe = /^https?:\/\//i;
            const safeLinkRe = /^(?:https?:\/\/|mailto:)/i;
            const hook = (node) => {
                if (!node || typeof node.hasAttribute !== 'function') return;
                if (node.hasAttribute('style')) {
                    const safeCss = sanitizeShareInlineCss(node.getAttribute('style'));
                    if (safeCss) {
                        node.setAttribute('style', safeCss);
                    } else {
                        node.removeAttribute('style');
                    }
                }
                const tagName = String(node.tagName || '').toUpperCase();
                if (tagName === 'A') {
                    const href = String(node.getAttribute('href') || '').trim();
                    if (href && safeLinkRe.test(href)) {
                        node.setAttribute('target', '_blank');
                        node.setAttribute('rel', 'noopener noreferrer');
                    } else {
                        node.removeAttribute('href');
                        node.removeAttribute('target');
                        node.removeAttribute('rel');
                    }
                } else if (tagName === 'IMG') {
                    const src = String(node.getAttribute('src') || '').trim();
                    if (src && (safeHttpUrlRe.test(src) || safeDataImageRe.test(src))) {
                        node.setAttribute('referrerpolicy', 'no-referrer');
                        node.setAttribute('loading', 'lazy');
                    } else {
                        node.removeAttribute('src');
                    }
                }
            };
            try {
                window.DOMPurify.addHook('afterSanitizeAttributes', hook);
                sanitizedBody = window.DOMPurify.sanitize(rawHtml, {
                    USE_PROFILES: { html: true },
                    ALLOWED_TAGS: [
                        'a', 'b', 'i', 'u', 'strong', 'em', 'p', 'br', 'div', 'span', 'img',
                        'table', 'tr', 'td', 'th', 'thead', 'tbody', 'tfoot', 'ul', 'ol', 'li',
                        'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre', 'code', 'hr',
                        'center', 'small', 'sub', 'sup', 's', 'del', 'ins', 'font'
                    ],
                    ALLOWED_ATTR: [
                        'href', 'src', 'alt', 'title', 'style', 'class', 'width', 'height',
                        'align', 'valign', 'bgcolor', 'color', 'border', 'cellpadding',
                        'cellspacing', 'colspan', 'rowspan', 'target', 'rel', 'referrerpolicy', 'loading'
                    ],
                    ALLOW_DATA_ATTR: false,
                    FORBID_TAGS: [
                        'script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'button',
                        'textarea', 'select', 'meta', 'base', 'link', 'svg', 'math', 'audio', 'video', 'source'
                    ],
                    FORBID_ATTR: ['onerror', 'onload', 'onclick', 'onmouseover', 'onfocus', 'onblur', 'srcset', 'formaction']
                });
            } finally {
                window.DOMPurify.removeHook('afterSanitizeAttributes');
            }
        } else {
            sanitizedBody = `<pre style="white-space:pre-wrap;word-break:break-word;">${escapeHtml(rawHtml)}</pre>`;
        }

        return `<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="referrer" content="no-referrer">
    <style>
        html { height: 100%; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, 'PingFang SC', 'Microsoft YaHei', sans-serif;
            font-size: 14.5px;
            line-height: 1.65;
            color: #1e293b;
            margin: 0;
            padding: 18px 20px 28px;
            background-color: #ffffff;
            min-height: 100%;
            box-sizing: border-box;
            overflow-x: auto;
            overflow-y: auto;
            word-break: break-word;
        }
        img {
            max-width: 100%;
            height: auto;
        }
        table {
            max-width: 100%;
        }
        a {
            color: #0284c7;
        }
    </style>
</head>
<body>${sanitizedBody}</body>
</html>`;
    }

    function measureIframeContentHeight(iframe) {
        if (!iframe || !iframe.contentDocument) return 0;
        const doc = iframe.contentDocument;
        const body = doc.body;
        const html = doc.documentElement;
        if (!body || !html) return 0;

        const bodyHeight = Math.max(body.scrollHeight || 0, body.offsetHeight || 0);
        let maxChildBottom = 0;
        const children = body.children;
        for (let i = 0; i < children.length; i += 1) {
            const rect = children[i].getBoundingClientRect();
            if (rect && Number.isFinite(rect.bottom)) {
                maxChildBottom = Math.max(maxChildBottom, rect.bottom);
            }
        }
        const bodyStyle = doc.defaultView ? doc.defaultView.getComputedStyle(body) : null;
        const paddingBottom = bodyStyle ? (parseFloat(bodyStyle.paddingBottom) || 0) : 0;
        const marginBottom = bodyStyle ? (parseFloat(bodyStyle.marginBottom) || 0) : 0;
        const measuredFromChildren = maxChildBottom > 0
            ? Math.ceil(maxChildBottom + paddingBottom + marginBottom)
            : 0;
        const currentFrameHeight = iframe.clientHeight || 0;
        const htmlScrollHeight = html.scrollHeight || 0;
        const overflowedHtmlHeight = htmlScrollHeight > currentFrameHeight + 2 ? htmlScrollHeight : 0;
        return Math.max(bodyHeight, measuredFromChildren, overflowedHtmlHeight);
    }

    function bindAdaptiveIframeHeight(iframe, resources, minHeight = 360) {
        cleanupIframeResources(resources);
        const adjustHeight = () => {
            if (!iframe || !iframe.isConnected) return;
            try {
                const contentHeight = measureIframeContentHeight(iframe);
                if (contentHeight > 0) {
                    const nextHeight = Math.max(contentHeight + 24, minHeight);
                    const currentHeight = parseFloat(iframe.style.height) || 0;
                    if (Math.abs(currentHeight - nextHeight) > 2) {
                        iframe.style.height = `${nextHeight}px`;
                    }
                }
            } catch (e) {
                console.warn('Adjust share iframe height skipped:', e);
            }
        };

        iframe.addEventListener('load', () => {
            adjustHeight();
            [100, 300, 600, 1200, 2200].forEach((delay) => {
                resources.timers.push(window.setTimeout(adjustHeight, delay));
            });
            try {
                if (iframe.contentDocument && iframe.contentDocument.body) {
                    resources.observer = new MutationObserver(adjustHeight);
                    resources.observer.observe(iframe.contentDocument.body, {
                        childList: true,
                        subtree: true,
                        attributes: true
                    });
                    if (typeof ResizeObserver === 'function') {
                        resources.resizeObserver = new ResizeObserver(adjustHeight);
                        resources.resizeObserver.observe(iframe.contentDocument.body);
                    }
                    iframe.contentDocument.querySelectorAll('img').forEach((img) => {
                        const handleBrokenImage = () => {
                            const altText = String(img.getAttribute('alt') || '').trim();
                            if (!altText) {
                                img.style.display = 'none';
                            } else if (img.parentNode && iframe.contentDocument) {
                                const fallback = iframe.contentDocument.createElement('span');
                                fallback.textContent = altText;
                                fallback.style.cssText = 'display:inline-block;font-weight:600;color:#475569;font-size:14px;';
                                img.replaceWith(fallback);
                            }
                            adjustHeight();
                        };
                        img.addEventListener('load', adjustHeight);
                        img.addEventListener('error', handleBrokenImage);
                        if (img.complete && img.naturalWidth === 0) {
                            handleBrokenImage();
                        }
                    });
                }
            } catch (e) {
                console.warn('Iframe observer attach skipped:', e);
            }
        });
    }

    function renderAttachments(attachments) {
        if (!Array.isArray(attachments) || attachments.length === 0) return '';
        return `
            <div class="attachments-section">
                <div class="attachments-title">
                    ${ICONS.paperclip}
                    <span>附件 (${attachments.length})</span>
                </div>
                <div class="attachments-grid">
                    ${attachments.map((att) => {
                        const name = att.name || att.filename || '未命名附件';
                        const size = att.size ? formatBytes(att.size) : '';
                        return `
                            <div class="attachment-card">
                                <div class="attachment-icon-wrapper">${getAttachmentIconSvg(name)}</div>
                                <div class="attachment-details">
                                    <div class="attachment-name" title="${escapeHtml(name)}">${escapeHtml(name)}</div>
                                    ${size ? `<div class="attachment-size">${escapeHtml(size)}</div>` : ''}
                                </div>
                            </div>
                        `;
                    }).join('')}
                </div>
            </div>
        `;
    }

    function isHtmlEmail(email) {
        const bodyType = String(email?.body_type || '').toLowerCase();
        const body = String(email?.body || '');
        if (bodyType === 'html') return true;
        return /<(?:html|body|div|p|table|br|a)\b/i.test(body);
    }

    function renderEmailDetail(email) {
        cleanupIframeResources(detailIframeResources);
        currentEmailDetail = email || {};

        const initials = getInitials(email.from);
        const color = getAvatarColor(email.from);
        const senderName = cleanSenderName(email.from);
        const rawSender = String(email.from || '');
        const emailAddress = rawSender.includes('<') ? rawSender.substring(rawSender.indexOf('<')) : '';
        const htmlMode = isHtmlEmail(email);

        renderOtpBannerSlot(email);

        const detailPanel = document.getElementById('shareEmailDetail');
        if (!detailPanel) return;

        detailPanel.innerHTML = `
            <div class="detail-card">
                <div class="detail-header">
                    <div class="detail-subject-row">
                        <h2 class="detail-subject">${escapeHtml(email.subject || '无主题')}</h2>
                        <div class="detail-actions">
                            <button type="button" class="detail-action-btn" data-action="fullscreen" title="全屏阅读邮件">
                                ${ICONS.fullscreen}
                                <span>全屏阅读</span>
                            </button>
                        </div>
                    </div>
                    <div class="detail-meta-row">
                        <div class="detail-meta-avatar" style="background-color: ${color}">
                            ${escapeHtml(initials)}
                        </div>
                        <div class="detail-meta-info">
                            <div class="detail-sender">
                                <span>${escapeHtml(senderName)}</span>
                                ${emailAddress ? `<span class="detail-sender-addr">${escapeHtml(emailAddress)}</span>` : ''}
                            </div>
                            <div class="detail-recipients">
                                <strong>收件人：</strong>${escapeHtml(email.to || '-')}
                                ${email.cc ? ` &nbsp;·&nbsp; <strong>抄送：</strong>${escapeHtml(email.cc)}` : ''}
                            </div>
                        </div>
                        <div class="detail-date">${escapeHtml(formatDate(email.date))}</div>
                    </div>
                </div>
                ${renderAttachments(email.attachments)}
                <div class="detail-body-wrapper">
                    ${htmlMode
                        ? '<div class="iframe-container"><iframe id="shareEmailBodyFrame" title="邮件正文" sandbox="allow-popups allow-popups-to-escape-sandbox"></iframe></div>'
                        : `<pre class="plain-text-body">${escapeHtml(email.body || '')}</pre>`
                    }
                </div>
            </div>
        `;

        const detailSheet = document.getElementById('shareDetailSheet');
        if (detailSheet) {
            detailSheet.scrollTop = 0;
        }

        if (htmlMode) {
            const iframe = document.getElementById('shareEmailBodyFrame');
            if (iframe) {
                bindAdaptiveIframeHeight(iframe, detailIframeResources, 360);
                iframe.srcdoc = buildSanitizedEmailDocument(String(email.body || ''));
            }
        }
    }

    async function selectEmail(emailId) {
        if (!emailId) return;
        const targetId = String(emailId);
        selectedEmailId = targetId;

        const email = currentEmails.find((item) => String(item.id) === targetId);
        if (!email) return;

        // 本地只读态清除未读圆点（不向服务器发起任何写请求）
        if (email.is_read === false) {
            email.is_read = true;
            renderEmailList();
        } else {
            document.querySelectorAll('.email-item-btn').forEach((btn) => {
                btn.classList.toggle('active', btn.dataset.id === targetId);
            });
        }

        const appBody = document.getElementById('appBody');
        if (appBody) {
            appBody.classList.add('show-detail');
        }

        const cacheKey = getDetailCacheKey(email);
        if (emailDetailCache.has(cacheKey)) {
            renderEmailDetail(emailDetailCache.get(cacheKey));
            return;
        }

        const mySeq = ++detailRequestSeq;
        cleanupIframeResources(detailIframeResources);
        clearOtpBannerSlot();

        const detailPanel = document.getElementById('shareEmailDetail');
        if (detailPanel) {
            detailPanel.innerHTML = `
                <div class="empty-state">
                    <div class="loading-spinner"></div>
                    <h3>正在加载邮件正文...</h3>
                    <p>正在拉取完整邮件内容，请稍候。</p>
                </div>
            `;
        }

        try {
            const data = await requestJson(buildDetailUrl(email));
            if (mySeq !== detailRequestSeq) return;
            const detail = data.email || {};
            emailDetailCache.set(cacheKey, detail);
            renderEmailDetail(detail);
        } catch (error) {
            if (mySeq !== detailRequestSeq) return;
            if (error.httpStatus === 404 && ['expired', 'revoked', 'invalid'].includes(error.statusCode)) {
                showInvalid(error.message, error.statusCode);
                return;
            }
            if (detailPanel) {
                detailPanel.innerHTML = `
                    <div class="empty-state">
                        <div class="empty-icon-wrapper is-danger">${ICONS.alert}</div>
                        <h3>加载邮件详情失败</h3>
                        <p>${escapeHtml(error.message)}</p>
                        <button type="button" class="empty-retry-btn" data-action="retry-detail">重试</button>
                    </div>
                `;
            }
        }
    }

    // --- Fullscreen Read-Only Modal ---
    function openFullscreenEmail() {
        if (!currentEmailDetail) return;
        const modal = document.getElementById('shareFullscreenModal');
        const titleEl = document.getElementById('shareFullscreenTitle');
        const contentEl = document.getElementById('shareFullscreenContent');
        if (!modal || !contentEl) return;

        cleanupIframeResources(fullscreenIframeResources);
        if (titleEl) {
            titleEl.textContent = currentEmailDetail.subject || '邮件正文';
        }
        contentEl.innerHTML = '';

        if (isHtmlEmail(currentEmailDetail)) {
            const iframe = document.createElement('iframe');
            iframe.title = '全屏邮件正文';
            iframe.setAttribute('sandbox', 'allow-popups allow-popups-to-escape-sandbox');
            bindAdaptiveIframeHeight(iframe, fullscreenIframeResources, 520);
            iframe.srcdoc = buildSanitizedEmailDocument(String(currentEmailDetail.body || ''));
            contentEl.appendChild(iframe);
        } else {
            const pre = document.createElement('pre');
            pre.className = 'plain-text-body';
            pre.style.maxWidth = '880px';
            pre.style.margin = '0 auto';
            pre.style.background = '#ffffff';
            pre.style.color = '#0f172a';
            pre.style.border = 'none';
            pre.textContent = String(currentEmailDetail.body || '');
            contentEl.appendChild(pre);
        }

        modal.hidden = false;
    }

    function closeFullscreenEmail() {
        cleanupIframeResources(fullscreenIframeResources);
        const modal = document.getElementById('shareFullscreenModal');
        if (modal) modal.hidden = true;
    }

    // --- UI Controls Setup (Bound Strictly Once) ---
    function setupSearch() {
        const searchInput = document.getElementById('emailSearchInput');
        const clearBtn = document.getElementById('searchClearBtn');
        if (!searchInput) return;

        searchInput.addEventListener('input', () => {
            if (clearBtn) clearBtn.hidden = searchInput.value.trim() === '';
            renderEmailList();
        });

        if (clearBtn) {
            clearBtn.addEventListener('click', () => {
                searchInput.value = '';
                clearBtn.hidden = true;
                renderEmailList();
                searchInput.focus();
            });
        }
    }

    function setupTheme() {
        const toggleBtn = document.getElementById('themeToggleBtn');
        if (!toggleBtn) return;
        toggleBtn.addEventListener('click', () => {
            const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
            const nextTheme = isDark ? 'light' : 'dark';
            document.documentElement.setAttribute('data-theme', nextTheme);
            try {
                localStorage.setItem('theme', nextTheme);
            } catch (e) {
                // ignore storage errors
            }
        });
    }

    function setupCopyEmail() {
        const copyEmailPill = document.getElementById('copyEmailPill');
        if (!copyEmailPill) return;
        copyEmailPill.addEventListener('click', () => {
            const emailTitle = document.getElementById('shareEmailTitle');
            const emailText = emailTitle ? emailTitle.textContent.trim() : '';
            if (emailText && emailText.includes('@')) {
                copyText(emailText, '已复制邮箱地址');
            }
        });
    }

    function setupRefreshAndShortcuts() {
        const refreshBtn = document.getElementById('shareRefreshBtn');
        if (refreshBtn) {
            refreshBtn.addEventListener('click', () => {
                if (!isLoading) {
                    void loadEmails({ force: true, showSuccessToast: true });
                }
            });
        }

        const fsCloseBtn = document.getElementById('shareFullscreenCloseBtn');
        if (fsCloseBtn) {
            fsCloseBtn.addEventListener('click', closeFullscreenEmail);
        }

        const fsModal = document.getElementById('shareFullscreenModal');
        if (fsModal) {
            fsModal.addEventListener('click', (event) => {
                if (event.target === fsModal) {
                    closeFullscreenEmail();
                }
            });
        }

        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') {
                const modal = document.getElementById('shareFullscreenModal');
                if (modal && !modal.hidden) {
                    closeFullscreenEmail();
                }
                return;
            }
            const activeTag = document.activeElement?.tagName?.toLowerCase();
            if (activeTag === 'input' || activeTag === 'textarea' || event.ctrlKey || event.metaKey || event.altKey) {
                return;
            }
            if (event.key === '/' || event.key === 'f') {
                const input = document.getElementById('emailSearchInput');
                if (input && event.key === '/') {
                    event.preventDefault();
                    input.focus();
                }
            } else if (event.key.toLowerCase() === 'r') {
                if (!isLoading) {
                    event.preventDefault();
                    void loadEmails({ force: true, showSuccessToast: true });
                }
            }
        });
    }

    function setupGlobalDelegation() {
        document.addEventListener('click', (event) => {
            // 1. 一键复制验证码（列表小胶囊 / 详情水滴大岛）
            const otpBtn = event.target.closest('[data-copy-otp]');
            if (otpBtn) {
                event.preventDefault();
                event.stopPropagation();
                const code = otpBtn.dataset.copyOtp || '';
                if (code) {
                    copyText(code, `验证码 ${code} 已复制`);
                }
                return;
            }

            // 2. 全屏阅读 / 重试操作
            const actionBtn = event.target.closest('[data-action]');
            if (actionBtn) {
                const action = actionBtn.dataset.action;
                if (action === 'fullscreen') {
                    openFullscreenEmail();
                } else if (action === 'retry-list') {
                    void loadEmails({ force: true });
                } else if (action === 'retry-detail' && selectedEmailId) {
                    void selectEmail(selectedEmailId);
                }
                return;
            }

            // 3. 切换文件夹（收件箱 / 垃圾邮件）
            const folderBtn = event.target.closest('.folder-btn');
            if (folderBtn) {
                const targetFolder = folderBtn.dataset.folder || 'inbox';
                if (targetFolder === currentFolder && currentEmails.length > 0 && !isLoading) {
                    return;
                }
                currentFolder = targetFolder;
                document.querySelectorAll('.folder-btn').forEach((btn) => {
                    const isActive = btn === folderBtn;
                    btn.classList.toggle('active', isActive);
                    btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
                });
                const appBody = document.getElementById('appBody');
                if (appBody) appBody.classList.remove('show-detail');
                void loadEmails();
                return;
            }

            // 4. 选中邮件
            const emailItem = event.target.closest('.email-item-btn');
            if (emailItem) {
                void selectEmail(emailItem.dataset.id);
                return;
            }

            // 5. 移动端返回列表
            if (event.target.closest('#mobileBackBtn')) {
                const appBody = document.getElementById('appBody');
                if (appBody) appBody.classList.remove('show-detail');
            }
        });

        // 键盘回车 / 空格打开聚焦的邮件行
        document.addEventListener('keydown', (event) => {
            if (event.key !== 'Enter' && event.key !== ' ') return;
            const emailItem = event.target.closest?.('.email-item-btn');
            if (emailItem && !event.target.closest('[data-copy-otp]')) {
                event.preventDefault();
                void selectEmail(emailItem.dataset.id);
            }
        });
    }

    // --- Initialization (Strictly Once) ---
    async function initializeSharePage() {
        if (isInitialized) return;
        isInitialized = true;

        setupTheme();
        setupSearch();
        setupCopyEmail();
        setupRefreshAndShortcuts();
        setupGlobalDelegation();

        if (!token) {
            showInvalid('分享链接不可用', 'invalid');
            return;
        }

        try {
            const status = await requestJson(`/api/share/email/${encodeURIComponent(token)}/status`);
            const emailText = status.email || '共享邮箱';
            const titleElement = document.getElementById('shareEmailTitle');
            if (titleElement) titleElement.textContent = emailText;

            const headerAvatar = document.getElementById('headerUserAvatar');
            if (headerAvatar) {
                headerAvatar.textContent = getInitials(emailText);
                headerAvatar.style.backgroundColor = getAvatarColor(emailText);
            }

            showContent(status);
            await loadEmails();
        } catch (error) {
            showInvalid(error.message, error.statusCode || 'invalid');
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initializeSharePage, { once: true });
    } else {
        void initializeSharePage();
    }
})();
