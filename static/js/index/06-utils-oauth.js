        /* global accountsCache, confirmDeleteCurrentEmail, copyTextToClipboard, currentAccount, currentEmailId, currentEmails, currentGroupId, escapeHtml, escapeJs, getAppTimeZone, groups, isMobileLayout, isTempEmailGroup, refreshEmails, selectAccount, selectEmail, selectGroup, showAddAccountModal, showAddGroupModal, showEmailShareManagementModal, showExportModal, showRefreshModal, showSettingsModal, showTagManagementModal, showToast, toggleEmailUnreadFilter, toggleGroupPanelCollapse, toggleTheme */

        // ==================== 工具函数 ====================

        // 格式化日期
        function formatDate(dateStr) {
            if (!dateStr) return '';
            try {
                let normalizedDate = dateStr;
                if (typeof dateStr === 'number' || /^\d+$/.test(String(dateStr))) {
                    const timestamp = Number(dateStr);
                    normalizedDate = timestamp < 1000000000000 ? timestamp * 1000 : timestamp;
                }

                const date = new Date(normalizedDate);
                if (isNaN(date.getTime())) return dateStr;

                const now = new Date();
                const timeZone = getAppTimeZone();
                const dateKeyFormatter = new Intl.DateTimeFormat('en-CA', {
                    timeZone,
                    year: 'numeric',
                    month: '2-digit',
                    day: '2-digit'
                });
                const isToday = dateKeyFormatter.format(date) === dateKeyFormatter.format(now);

                if (isToday) {
                    return '今天 ' + date.toLocaleTimeString('zh-CN', {
                        timeZone,
                        hour: '2-digit',
                        minute: '2-digit'
                    });
                } else {
                    return date.toLocaleDateString('zh-CN', {
                        timeZone,
                        year: 'numeric',
                        month: 'long',
                        day: 'numeric'
                    }) + ' ' + date.toLocaleTimeString('zh-CN', {
                        timeZone,
                        hour: '2-digit',
                        minute: '2-digit'
                    });
                }
            } catch (e) {
                return dateStr;
            }
        }

        // ==================== 验证码 (OTP) 智能提取与一键复制 ====================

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
                .replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, ' ')
                .replace(/\r\n?/g, '\n')
                .replace(/[ \t\f\v]+/g, ' ')
                .replace(/\n[ \t]+/g, '\n')
                .replace(/\n{3,}/g, '\n\n')
                .trim();
        }

        function normalizeOtpToken(raw) {
            const trimmed = String(raw || '').trim();
            if (/^\d{3}[-\s]\d{3}$/.test(trimmed)) {
                return trimmed.replace(/[-\s]/g, '');
            }
            if (/^\d{4}[-\s]\d{4}$/.test(trimmed)) {
                return trimmed.replace(/[-\s]/g, '');
            }
            if (/^G-(\d{6})$/i.test(trimmed)) {
                return trimmed.slice(2);
            }
            return trimmed;
        }

        function isLikelyOtpCandidate(rawCode, textBefore = '', textAfter = '') {
            const raw = String(rawCode || '').trim();
            const token = normalizeOtpToken(raw);
            if (!/^[A-Za-z0-9]{4,8}$/.test(token)) return false;
            const digitCount = (token.match(/\d/g) || []).length;
            const letterCount = (token.match(/[A-Za-z]/g) || []).length;
            if (letterCount === 0) {
                if (digitCount < 4) return false;
            } else {
                // 字母+数字混合验证码（如 5689f3 / A7B92K / a9b4c2）：至少 5 位且至少含 2 个数字
                if (token.length < 5) return false;
                const isHexSix = /^[0-9a-fA-F]{6,8}$/.test(token);
                if (digitCount < (isHexSix ? 2 : 3)) return false;
                // 排除常见版本号（如 v2026 / v1024）
                if (/^v\d+$/i.test(token)) return false;
            }
            // 排除常见年份（如 1999、2024、2026）
            if (/^(19|20)\d{2}$/.test(token)) return false;
            // 排除颜色码、金额、版本号、路径、日期、时间片段
            if (/[#$¥€£@/.]$/.test(textBefore)) return false;
            if (/\d[-/:]\s*$/.test(textBefore)) return false;
            if (/^[-/:]\d/.test(textAfter)) return false;
            // 排除时长、尺寸、金额等带单位的数字（如 10 minutes / 300 秒 / 1000 px）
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

            // 1. 关键词在前（允许中间有简短引导语，如 "to continue:", "for ChatGPT is:", "（10分钟内有效）："）
            let kwMatch;
            while ((kwMatch = otpKeywordRegex.exec(combined)) !== null) {
                const start = kwMatch.index + kwMatch[0].length;
                const windowText = combined.slice(start, start + 110);
                const sentenceBreak = windowText.search(/[.。!?！？]\s+(?=[A-Za-z\u4e00-\u9fa5])/);
                if (sentenceBreak > 0) {
                    const beforeBreak = windowText.slice(0, sentenceBreak);
                    const hitBeforeBreak = findOtpInWindow(beforeBreak);
                    if (hitBeforeBreak) return hitBeforeBreak;
                }
                const hit = findOtpInWindow(windowText);
                if (hit) return hit;
            }

            // 2. 验证码在关键词之前（如 "739104 is your security code" / "482910 为您的验证码"）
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

            // 3. 明确具有验证意图的邮件：优先提取主题数字、正文独立行数字、或正文前段数字
            const hasOtpIntent = /(?:验证码|校验码|动态码|安全码|确认码|一次性密码|verification\s*code|security\s*code|passcode|one[- ]time|otp|login\s*code|sign[- ]in\s*code|confirmation\s*code|auth(?:entication)?\s*code|verify\s+your\s+(?:email|account|identity)|confirm\s+your\s+(?:email|account|sign[- ]in))/i.test(combined);
            if (hasOtpIntent) {
                const subjectHit = findOtpInWindow(cleanSubject, { digitsOnly: true });
                if (subjectHit) return subjectHit;

                // 优先匹配独占一行的验证码（常见于 HTML 卡片样式）
                const lines = cleanBody.split('\n');
                for (const line of lines) {
                    const trimmedLine = line.trim();
                    if (/^(?:G-\d{6}|\d{3}[-\s]\d{3}|\d{4}[-\s]\d{4}|\d{4,8})$/.test(trimmedLine) && isLikelyOtpCandidate(trimmedLine)) {
                        return normalizeOtpToken(trimmedLine);
                    }
                }

                // 其次匹配正文前 320 字内独立数字验证码
                const bodyHead = cleanBody.slice(0, 320);
                const bodyHit = findOtpInWindow(bodyHead, { digitsOnly: true });
                if (bodyHit) return bodyHit;
            }

            return '';
        }

        function copyVerificationCode(code, event) {
            if (event) {
                event.preventDefault();
                event.stopPropagation();
            }
            const normalized = String(code || '').trim();
            if (!normalized) return;

            const feedback = () => {
                if (typeof showToast === 'function') {
                    showToast(`验证码 ${normalized} 已复制`, 'success');
                }
            };

            if (typeof copyTextToClipboard === 'function') {
                copyTextToClipboard(normalized, `验证码 ${normalized} 已复制`);
                return;
            }
            if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                navigator.clipboard.writeText(normalized).then(feedback).catch(() => {
                    if (typeof showToast === 'function') showToast('复制失败，请手动复制', 'error');
                });
            }
        }

        // ==================== 全局命令面板 (Ctrl+K / Cmd+K) ====================

        let commandPaletteItems = [];
        let commandPaletteActiveIndex = 0;

        function buildCommandPaletteItems(query = '') {
            const q = String(query || '').trim().toLowerCase();
            const items = [];

            const actions = [
                {
                    id: 'act-refresh-mail',
                    group: '快捷操作',
                    title: '刷新当前邮箱邮件',
                    meta: 'R',
                    dot: '#2563eb',
                    run: () => typeof refreshEmails === 'function' && refreshEmails(),
                },
                {
                    id: 'act-theme',
                    group: '快捷操作',
                    title: '切换浅色 / 深色 / 跟随系统主题',
                    meta: '外观',
                    dot: '#8b5cf6',
                    run: () => typeof toggleTheme === 'function' && toggleTheme(),
                },
                {
                    id: 'act-unread',
                    group: '快捷操作',
                    title: '切换仅看未读邮件',
                    meta: '筛选',
                    dot: '#0ea5e9',
                    run: () => typeof toggleEmailUnreadFilter === 'function' && toggleEmailUnreadFilter(),
                },
                {
                    id: 'act-import',
                    group: '快捷操作',
                    title: '导入邮箱账号',
                    meta: '账号',
                    dot: '#10b981',
                    run: () => typeof showAddAccountModal === 'function' && showAddAccountModal(),
                },
                {
                    id: 'act-add-group',
                    group: '快捷操作',
                    title: '新建分组',
                    meta: '分组',
                    dot: '#10b981',
                    run: () => typeof showAddGroupModal === 'function' && showAddGroupModal(),
                },
                {
                    id: 'act-refresh-tokens',
                    group: '快捷操作',
                    title: '打开 Token 刷新管理',
                    meta: '管理',
                    dot: '#f59e0b',
                    run: () => typeof showRefreshModal === 'function' && showRefreshModal(),
                },
                {
                    id: 'act-shares',
                    group: '快捷操作',
                    title: '打开邮箱分享管理',
                    meta: '分享',
                    dot: '#06b6d4',
                    run: () => typeof showEmailShareManagementModal === 'function' && showEmailShareManagementModal(),
                },
                {
                    id: 'act-export',
                    group: '快捷操作',
                    title: '导出邮箱账号',
                    meta: '数据',
                    dot: '#6366f1',
                    run: () => typeof showExportModal === 'function' && showExportModal(),
                },
                {
                    id: 'act-tags',
                    group: '快捷操作',
                    title: '管理标签',
                    meta: '整理',
                    dot: '#ec4899',
                    run: () => typeof showTagManagementModal === 'function' && showTagManagementModal(),
                },
                {
                    id: 'act-settings',
                    group: '快捷操作',
                    title: '打开系统设置',
                    meta: '设置',
                    dot: '#64748b',
                    run: () => typeof showSettingsModal === 'function' && showSettingsModal(),
                },
                {
                    id: 'act-sidebar',
                    group: '快捷操作',
                    title: '打开 / 关闭全部分组目录 (G)',
                    meta: 'G',
                    dot: '#64748b',
                    run: () => typeof toggleGroupPanelCollapse === 'function' && toggleGroupPanelCollapse(),
                },
            ];

            actions.forEach(item => {
                if (!q || `${item.title} ${item.meta} ${item.group}`.toLowerCase().includes(q)) {
                    items.push(item);
                }
            });

            if (typeof groups !== 'undefined' && Array.isArray(groups)) {
                groups.forEach(group => {
                    const name = String(group.name || '');
                    if (!q || name.toLowerCase().includes(q)) {
                        items.push({
                            id: `grp-${group.id}`,
                            group: '切换到分组',
                            title: name,
                            meta: `${group.account_count || 0} 个账号`,
                            dot: group.color || '#2563eb',
                            run: () => typeof selectGroup === 'function' && selectGroup(group.id),
                        });
                    }
                });
            }

            if (typeof accountsCache !== 'undefined' && accountsCache && typeof accountsCache === 'object') {
                const seen = new Set();
                const allAccounts = [];
                Object.values(accountsCache).forEach(entry => {
                    const list = Array.isArray(entry) ? entry : (Array.isArray(entry?.accounts) ? entry.accounts : []);
                    list.forEach(acc => {
                        if (acc && acc.email && !seen.has(acc.email)) {
                            seen.add(acc.email);
                            allAccounts.push(acc);
                        }
                    });
                });

                let matchedAccounts = 0;
                for (const acc of allAccounts) {
                    if (matchedAccounts >= 20) break;
                    const haystack = `${acc.email} ${acc.remark || ''}`.toLowerCase();
                    if (!q || haystack.includes(q)) {
                        matchedAccounts += 1;
                        items.push({
                            id: `acc-${acc.id || acc.email}`,
                            group: '打开邮箱',
                            title: acc.email,
                            meta: acc.remark ? acc.remark.slice(0, 18) : (acc.provider || 'outlook'),
                            dot: acc.email === currentAccount ? '#2563eb' : '#94a3b8',
                            run: () => {
                                if (typeof selectAccount === 'function') {
                                    selectAccount(acc.email);
                                }
                            },
                        });
                    }
                }
            }

            return items;
        }

        function renderCommandPaletteList(query = '') {
            const listEl = document.getElementById('commandPaletteList');
            const countEl = document.getElementById('commandPaletteCount');
            if (!listEl) return;

            commandPaletteItems = buildCommandPaletteItems(query);
            commandPaletteActiveIndex = Math.min(commandPaletteActiveIndex, Math.max(0, commandPaletteItems.length - 1));

            if (countEl) {
                countEl.textContent = `${commandPaletteItems.length} 项`;
            }

            if (!commandPaletteItems.length) {
                listEl.innerHTML = '<div class="command-palette__empty">未找到匹配的分组、邮箱或命令</div>';
                return;
            }

            let html = '';
            let currentGroup = '';
            commandPaletteItems.forEach((item, index) => {
                if (item.group !== currentGroup) {
                    currentGroup = item.group;
                    html += `<div class="command-palette__group-label">${escapeHtml(currentGroup)}</div>`;
                }
                const isActive = index === commandPaletteActiveIndex;
                const rawDot = String(item.dot || '').trim();
                const safeDot = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(rawDot) ? rawDot : '#2563eb';
                html += `
                    <button type="button" class="command-palette__item ${isActive ? 'is-active' : ''}"
                        role="option" aria-selected="${isActive ? 'true' : 'false'}"
                        data-cmd-index="${index}">
                        <span class="command-palette__item-main">
                            <span class="command-palette__item-dot" style="background:${safeDot}"></span>
                            <span class="command-palette__item-title">${escapeHtml(item.title)}</span>
                        </span>
                        ${item.meta ? `<span class="command-palette__item-meta">${escapeHtml(item.meta)}</span>` : ''}
                    </button>
                `;
            });
            listEl.innerHTML = html;

            const activeBtn = listEl.querySelector('.command-palette__item.is-active');
            if (activeBtn && typeof activeBtn.scrollIntoView === 'function') {
                activeBtn.scrollIntoView({ block: 'nearest' });
            }
        }

        function executeCommandPaletteItem(index) {
            const item = commandPaletteItems[index];
            if (!item) return;
            closeCommandPalette();
            if (typeof item.run === 'function') {
                item.run();
            }
        }

        function openCommandPalette() {
            const modal = document.getElementById('commandPaletteModal');
            const input = document.getElementById('commandPaletteInput');
            if (!modal) return;
            modal.classList.add('show');
            modal.setAttribute('aria-hidden', 'false');
            commandPaletteActiveIndex = 0;
            if (input) {
                input.value = '';
                input.focus();
            }
            renderCommandPaletteList('');
        }

        function closeCommandPalette() {
            const modal = document.getElementById('commandPaletteModal');
            if (!modal) return;
            modal.classList.remove('show');
            modal.setAttribute('aria-hidden', 'true');
        }

        function isCommandPaletteOpen() {
            return !!document.getElementById('commandPaletteModal')?.classList.contains('show');
        }

        // ==================== 全局键盘快捷键导航 ====================

        function isTypingTarget(target) {
            if (!target) return false;
            const tag = String(target.tagName || '').toLowerCase();
            return tag === 'input' || tag === 'textarea' || tag === 'select' || target.isContentEditable;
        }

        function hasAnyBlockingModalOpen() {
            return !!document.querySelector('.modal.show, .fullscreen-email-modal.show');
        }

        function navigateVisibleEmailByDelta(delta) {
            const rows = Array.from(document.querySelectorAll('#emailList .email-item[data-email-id]'));
            if (!rows.length) return;
            let currentIdx = rows.findIndex(el => el.dataset.emailId === String(currentEmailId || ''));
            if (currentIdx === -1) {
                currentIdx = delta > 0 ? 0 : rows.length - 1;
            } else {
                currentIdx = Math.max(0, Math.min(rows.length - 1, currentIdx + delta));
            }
            const targetRow = rows[currentIdx];
            if (!targetRow) return;
            targetRow.click();
            if (typeof targetRow.scrollIntoView === 'function') {
                targetRow.scrollIntoView({ block: 'nearest' });
            }
        }

        function initCommandPaletteAndShortcuts() {
            const input = document.getElementById('commandPaletteInput');
            const listEl = document.getElementById('commandPaletteList');

            if (input && input.dataset.cmdBound !== 'true') {
                input.dataset.cmdBound = 'true';
                input.addEventListener('input', () => {
                    commandPaletteActiveIndex = 0;
                    renderCommandPaletteList(input.value);
                });
                input.addEventListener('keydown', (e) => {
                    if (e.key === 'ArrowDown') {
                        e.preventDefault();
                        if (commandPaletteItems.length) {
                            commandPaletteActiveIndex = (commandPaletteActiveIndex + 1) % commandPaletteItems.length;
                            renderCommandPaletteList(input.value);
                        }
                    } else if (e.key === 'ArrowUp') {
                        e.preventDefault();
                        if (commandPaletteItems.length) {
                            commandPaletteActiveIndex = (commandPaletteActiveIndex - 1 + commandPaletteItems.length) % commandPaletteItems.length;
                            renderCommandPaletteList(input.value);
                        }
                    } else if (e.key === 'Enter') {
                        e.preventDefault();
                        executeCommandPaletteItem(commandPaletteActiveIndex);
                    } else if (e.key === 'Escape') {
                        e.preventDefault();
                        e.stopPropagation();
                        closeCommandPalette();
                    }
                });
            }

            if (listEl && listEl.dataset.cmdBound !== 'true') {
                listEl.dataset.cmdBound = 'true';
                listEl.addEventListener('click', (e) => {
                    const btn = e.target.closest('.command-palette__item[data-cmd-index]');
                    if (!btn) return;
                    executeCommandPaletteItem(Number(btn.dataset.cmdIndex || 0));
                });
            }

            if (!window._globalShortcutsBound) {
                window._globalShortcutsBound = true;
                document.addEventListener('keydown', (e) => {
                    // Ctrl+K / Cmd+K 随时唤起命令面板
                    if ((e.ctrlKey || e.metaKey) && String(e.key || '').toLowerCase() === 'k') {
                        e.preventDefault();
                        if (isCommandPaletteOpen()) {
                            closeCommandPalette();
                        } else {
                            openCommandPalette();
                        }
                        return;
                    }

                    if (isCommandPaletteOpen()) {
                        if (e.key === 'Escape') {
                            e.preventDefault();
                            closeCommandPalette();
                        }
                        return;
                    }

                    if (isTypingTarget(e.target) || hasAnyBlockingModalOpen() || e.ctrlKey || e.metaKey || e.altKey) {
                        return;
                    }

                    const key = e.key;
                    if (key === 'ArrowDown' || key === 'j' || key === 'J') {
                        if (document.querySelectorAll('#emailList .email-item[data-email-id]').length) {
                            e.preventDefault();
                            navigateVisibleEmailByDelta(1);
                        }
                    } else if (key === 'ArrowUp' || key === 'k' || key === 'K') {
                        if (document.querySelectorAll('#emailList .email-item[data-email-id]').length) {
                            e.preventDefault();
                            navigateVisibleEmailByDelta(-1);
                        }
                    } else if (key === 'r' || key === 'R') {
                        if (currentAccount && typeof refreshEmails === 'function') {
                            e.preventDefault();
                            refreshEmails();
                        }
                    } else if (key === 'g' || key === 'G') {
                        if (typeof toggleAllGroupsPopover === 'function') {
                            e.preventDefault();
                            toggleAllGroupsPopover();
                        }
                    } else if (key === '/') {
                        const filterInput = document.getElementById('emailListSearchInput');
                        if (filterInput) {
                            e.preventDefault();
                            const panel = document.getElementById('emailListPanel');
                            if (panel && !panel.classList.contains('is-drawer-open') && typeof toggleFullEmailListDrawer === 'function') {
                                toggleFullEmailListDrawer();
                            }
                            filterInput.focus();
                            filterInput.select();
                        }
                    } else if (key === 'Delete') {
                        if (currentEmailId && typeof confirmDeleteCurrentEmail === 'function') {
                            e.preventDefault();
                            confirmDeleteCurrentEmail();
                        }
                    }
                });
            }
        }

        document.addEventListener('DOMContentLoaded', initCommandPaletteAndShortcuts);

        window.extractVerificationCode = extractVerificationCode;
        window.copyVerificationCode = copyVerificationCode;
        window.openCommandPalette = openCommandPalette;
        window.closeCommandPalette = closeCommandPalette;
