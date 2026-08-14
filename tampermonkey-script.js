// ==UserScript==
// @name         ChatGPT Local Bridge Agent (v28.1 Quality Parity)
// @namespace    http://tampermonkey.net/
// @version      28.0
// @description  将本地 Codex/CCSwitch 请求桥接到 ChatGPT 网页，并把网页输出回传给本地 Agent 协议层
// @match        https://chatgpt.com/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @run-at       document-idle
// ==/UserScript==

(function() {
    'use strict';

    const BRIDGE_VERSION = '28.1-quality-parity';
    const BRIDGE_BASE = 'http://127.0.0.1:8000';
    const BRIDGE_TOKEN = ''; // 设置 BRIDGE_API_KEY 后在这里填写，留空则不发送认证头
    const POLL_TIMEOUT_MS = 12000;      // server default long-poll is 8s
    const RESPONSE_TIMEOUT_MS = 240000; // matches server default task timeout
    const EMPTY_START_TIMEOUT_MS = 45000;
    const CHECK_INTERVAL_MS = 120;
    const DONE_STABLE_TICKS = 5;   // 0.6s stable -> done
    const DONE_FORCE_STABLE_TICKS = 25; // 3s force done even if generating still shows
    const NEW_CHAT_SETTLE_MS = 1000;

    let isProcessing = false;

    console.log(`%c[Bridge] Tampermonkey bridge ${BRIDGE_VERSION} loaded`, 'color: green; font-weight: bold;');

    function sleep(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    function isVisibleElement(element) {
        if (!element) return false;
        const style = window.getComputedStyle(element);
        const rect = element.getBoundingClientRect();
        return style.display !== 'none' &&
               style.visibility !== 'hidden' &&
               rect.width > 0 &&
               rect.height > 0;
    }

    function isGenerating() {
        const buttons = [
            ...document.querySelectorAll('button[aria-label="Stop streaming"]'),
            ...document.querySelectorAll('button[data-testid="stop-button"]'),
            ...document.querySelectorAll('button[aria-label="停止生成"]'),
            ...document.querySelectorAll('button[aria-label="Stop"]'),
            ...document.querySelectorAll('button[data-testid="stop-generating-button"]'),
            ...document.querySelectorAll('button[aria-label="停止"]'),
            ...document.querySelectorAll('button.cursor-pointer:has(svg[class*="lucide-square"])'),
            ...document.querySelectorAll('button:has(> svg.icon-tabler-player-stop)')
        ];
        // Also check for the "thinking" indicator
        const thinkingIndicators = document.querySelectorAll('.thinking, [class*="thinking"], [class*="THINKING"]');
        if (thinkingIndicators.length > 0) return true;
        return buttons.some(button => isVisibleElement(button) && !button.disabled);
    }

    function getEditableInputNode() {
        return document.querySelector('#prompt-textarea .ProseMirror') ||
               document.querySelector('#prompt-textarea p') ||
               document.querySelector('.ProseMirror') ||
               document.querySelector('div[contenteditable="true"]') ||
               document.querySelector('#prompt-textarea') ||
               null;
    }

    function setInputValueInstantly(element, text) {
        element.focus();

        if (element.tagName === 'TEXTAREA' || element.tagName === 'INPUT') {
            try {
                const descriptor = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value') ||
                                   Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                if (descriptor && descriptor.set) {
                    descriptor.set.call(element, text);
                } else {
                    element.value = text;
                }
            } catch (e) {
                element.value = text;
            }
        } else {
            element.innerHTML = '';
            const inserted = document.execCommand('insertText', false, text);
            if (!inserted || !(element.innerText || '').trim()) {
                element.textContent = text;
            }
        }

        element.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
        element.dispatchEvent(new Event('change', { bubbles: true }));
        element.dispatchEvent(new Event('compositionend', { bubbles: true }));
    }

    function extractDownloadLinks(container) {
        if (!container) return '';
        let downloadInfo = '';
        const links = container.querySelectorAll('a[download], a[href*="sandbox:"], a[href*="backend-api"], a[href*="blob:"], a[target="_blank"]');
        links.forEach(link => {
            const fileName = link.getAttribute('download') || (link.innerText || '').trim() || 'file';
            const fileUrl = link.href;
            if (fileUrl && !fileUrl.startsWith('javascript:')) {
                downloadInfo += `\n\n[download:${fileName}] ${fileUrl}`;
            }
        });
        return downloadInfo;
    }

    function cleanAssistantText(text) {
        return (text || '')
            .replace(/^正在思考[\s\S]*?(?=\n|$)/, '')
            .replace(/^Thinking[\s\S]*?(?=\n|$)/, '')
            .trimStart();
    }

    function childrenMarkdown(element) {
        return Array.from(element.childNodes)
            .map(node => nodeToMarkdown(node))
            .join('');
    }

    function compactBlock(text) {
        return text.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
    }

    function codeLanguage(codeElement) {
        if (!codeElement) return '';
        for (const className of codeElement.classList || []) {
            if (className.startsWith('language-')) {
                return className.replace(/^language-/, '');
            }
        }
        return '';
    }

    function markdownTable(tableElement) {
        const rows = Array.from(tableElement.querySelectorAll('tr')).map(row =>
            Array.from(row.querySelectorAll('th,td')).map(cell => compactBlock(childrenMarkdown(cell)))
        ).filter(row => row.length > 0);

        if (!rows.length) return '';
        const lines = [];
        lines.push(`| ${rows[0].join(' | ')} |`);
        lines.push(`| ${rows[0].map(() => '---').join(' | ')} |`);
        for (const row of rows.slice(1)) {
            lines.push(`| ${row.join(' | ')} |`);
        }
        return `\n${lines.join('\n')}\n\n`;
    }

    function nodeToMarkdown(node) {
        if (node.nodeType === Node.TEXT_NODE) {
            return node.textContent || '';
        }
        if (node.nodeType !== Node.ELEMENT_NODE) {
            return '';
        }

        const element = node;
        const tag = element.tagName.toLowerCase();

        if (tag === 'pre') {
            const codeElement = element.querySelector('code');
            const codeText = (codeElement ? codeElement.innerText || codeElement.textContent : element.innerText || element.textContent || '').replace(/\n+$/, '');
            return `\n\`\`\`${codeLanguage(codeElement)}\n${codeText}\n\`\`\`\n\n`;
        }
        if (tag === 'code') {
            return `\`${element.innerText || element.textContent || ''}\``;
        }
        if (/^h[1-6]$/.test(tag)) {
            return `\n${'#'.repeat(Number(tag[1]))} ${compactBlock(childrenMarkdown(element))}\n\n`;
        }
        if (tag === 'p') {
            return `${compactBlock(childrenMarkdown(element))}\n\n`;
        }
        if (tag === 'br') {
            return '\n';
        }
        if (tag === 'ul') {
            return `${Array.from(element.children).map(child => `- ${compactBlock(childrenMarkdown(child))}`).join('\n')}\n\n`;
        }
        if (tag === 'ol') {
            return `${Array.from(element.children).map((child, index) => `${index + 1}. ${compactBlock(childrenMarkdown(child))}`).join('\n')}\n\n`;
        }
        if (tag === 'blockquote') {
            return `${compactBlock(childrenMarkdown(element)).split('\n').map(line => `> ${line}`).join('\n')}\n\n`;
        }
        if (tag === 'table') {
            return markdownTable(element);
        }
        if (tag === 'a') {
            const text = compactBlock(childrenMarkdown(element)) || element.href || '';
            if (element.href && text && text !== element.href) {
                return `[${text}](${element.href})`;
            }
            return text;
        }

        return childrenMarkdown(element);
    }

    function getMarkdownText(container) {
        if (!container) return '';
        return compactBlock(childrenMarkdown(container));
    }

    function getAssistantBlocks() {
        const blocks = [
            ...document.querySelectorAll('article[data-testid^="conversation-turn-"] [data-message-author-role="assistant"]'),
            ...document.querySelectorAll('[data-message-author-role="assistant"]'),
            ...document.querySelectorAll('article[data-testid^="conversation-turn-"] .markdown'),
            ...document.querySelectorAll('article .markdown')
        ];

        const unique = [];
        const seen = new Set();
        for (const block of blocks) {
            if (!seen.has(block)) {
                seen.add(block);
                unique.push(block);
            }
        }
        return unique;
    }

    function getAssistantSnapshot() {
        const blocks = getAssistantBlocks();
        const last = blocks.length ? blocks[blocks.length - 1] : null;
        if (!last) {
            return { count: 0, text: '' };
        }
        const markdown = last.querySelector && last.querySelector('.markdown') ? last.querySelector('.markdown') : last;
        const text = cleanAssistantText(getMarkdownText(markdown) || markdown.innerText || markdown.textContent || '');
        return {
            count: blocks.length,
            text: text + extractDownloadLinks(last)
        };
    }

    function computeCurrentTurnText(baseSnapshot, currentSnapshot) {
        if (currentSnapshot.count > baseSnapshot.count) {
            return currentSnapshot.text;
        }
        if (currentSnapshot.text && currentSnapshot.text !== baseSnapshot.text) {
            if (baseSnapshot.text && currentSnapshot.text.startsWith(baseSnapshot.text)) {
                return currentSnapshot.text.substring(baseSnapshot.text.length);
            }
            return currentSnapshot.text;
        }
        return '';
    }

    async function pushChunk(payload) {
        return new Promise(resolve => {
            GM_xmlhttpRequest({
                method: 'POST',
                url: `${BRIDGE_BASE}/push_chunk`,
                headers: Object.assign({ 'Content-Type': 'application/json' }, BRIDGE_TOKEN ? { 'Authorization': 'Bearer ' + BRIDGE_TOKEN } : {}),
                data: JSON.stringify(payload),
                timeout: 8000,
                onload: () => resolve(true),
                onerror: () => resolve(false),
                ontimeout: () => resolve(false)
            });
        });
    }

    async function findInputNodeWithRecovery() {
        for (let i = 0; i < 80; i++) {
            const inputNode = getEditableInputNode();
            if (inputNode) return inputNode;

            if (i === 30) {
                const newChatBtn = document.querySelector('a[href="/"]') ||
                                   document.querySelector('button[aria-label="New chat"]') ||
                                   document.querySelector('button[data-testid="create-new-chat-button"]') ||
                                   document.querySelector('button[aria-label="新聊天"]');
                if (newChatBtn) {
                    console.log('[Bridge] input not found; clicked New Chat to recover');
                    newChatBtn.click();
                }
            }
            await sleep(200);
        }
        return null;
    }

    async function openFreshChatIfRequested(freshChat) {
        if (!freshChat) return;

        const beforeCount = getAssistantBlocks().length;
        const newChatBtn = document.querySelector('a[href="/"]') ||
                           document.querySelector('button[aria-label="New chat"]') ||
                           document.querySelector('button[data-testid="create-new-chat-button"]') ||
                           document.querySelector('button[aria-label="新聊天"]');

        if (!newChatBtn || !isVisibleElement(newChatBtn)) {
            console.warn('[Bridge] fresh_chat requested, but New Chat control was not found');
            return;
        }

        newChatBtn.click();
        await sleep(NEW_CHAT_SETTLE_MS);

        for (let i = 0; i < 50; i++) {
            const inputNode = getEditableInputNode();
            const currentCount = getAssistantBlocks().length;
            if (inputNode && (!beforeCount || currentCount === 0 || currentCount < beforeCount)) {
                return;
            }
            await sleep(200);
        }

        console.warn('[Bridge] fresh_chat requested, but old conversation still appears visible');
    }

    function clickSend(inputNode) {
        const sendBtn = document.querySelector('button[data-testid="send-button"]') ||
                        document.querySelector('button[aria-label="Send prompt"]') ||
                        document.querySelector('button[aria-label="发送提示词"]') ||
                        document.querySelector('button[aria-label="Send"]');

        if (sendBtn && !sendBtn.disabled) {
            sendBtn.click();
            return;
        }

        inputNode.dispatchEvent(new KeyboardEvent('keydown', {
            key: 'Enter',
            code: 'Enter',
            keyCode: 13,
            which: 13,
            bubbles: true
        }));
    }

    async function waitForPreviousGenerationToStop() {
        for (let i = 0; i < 120; i++) {
            if (!isGenerating()) return;
            await sleep(500);
        }
        throw new Error('ChatGPT is still generating a previous answer');
    }

    async function watchAssistantResponse(taskId, taskToken, baseSnapshot) {
        const startedAt = Date.now();
        let lastText = '';
        let unchangedCount = 0;
        let hasStarted = false;

        return new Promise(resolve => {
            const interval = setInterval(async () => {
                try {
                    const elapsed = Date.now() - startedAt;
                    const currentSnapshot = getAssistantSnapshot();
                    const currentTurnText = computeCurrentTurnText(baseSnapshot, currentSnapshot);
                    if (hasStarted && currentTurnText) {
                        console.log('[Bridge] watching', 'len=', currentTurnText.length, 'unchanged=', unchangedCount, 'gen=', isGenerating());
                    }

                    if (currentTurnText && currentTurnText !== lastText) {
                        hasStarted = true;
                        const delta = currentTurnText.startsWith(lastText) ? currentTurnText.substring(lastText.length) : '';
                        lastText = currentTurnText;
                        unchangedCount = 0;
                        await pushChunk({
                            task_id: taskId,
                            task_token: taskToken,
                            status: 'chunk',
                            content: delta,
                            full_text: currentTurnText
                        });
                    } else if (hasStarted && currentTurnText === lastText && lastText) {
                        unchangedCount += 1;
                    }

                    if (!hasStarted && elapsed > EMPTY_START_TIMEOUT_MS && !isGenerating()) {
                        clearInterval(interval);
                        await pushChunk({ task_id: taskId, task_token: taskToken, status: 'error', error: 'ChatGPT did not start producing a new assistant turn' });
                        resolve();
                        return;
                    }

                    if (elapsed > RESPONSE_TIMEOUT_MS) {
                        clearInterval(interval);
                        await pushChunk({ task_id: taskId, task_token: taskToken, status: 'error', error: 'ChatGPT response timed out in browser' });
                        resolve();
                        return;
                    }

                    const generating = isGenerating();
                    const stableEnough = !generating && hasStarted && unchangedCount >= DONE_STABLE_TICKS;
                    const forceStable = hasStarted && unchangedCount >= DONE_FORCE_STABLE_TICKS;
                    if (stableEnough || forceStable) {
                        clearInterval(interval);
                        await pushChunk({
                            task_id: taskId,
                            task_token: taskToken,
                            status: 'done',
                            final_text: currentTurnText,
                            forced: forceStable && generating
                        });
                        console.log('[Bridge] completed task', taskId);
                        resolve();
                    }
                } catch (e) {
                    clearInterval(interval);
                    await pushChunk({ task_id: taskId, task_token: taskToken, status: 'error', error: e && e.message ? e.message : String(e) });
                    resolve();
                }
            }, CHECK_INTERVAL_MS);
        });
    }


    async function uploadFileToChatGPT(fileData, filename) {
        // Upload a file to ChatGPT web
        const fileInput = document.querySelector('input[type="file"]');
        if (!fileInput) {
            console.warn('[Bridge] File input not found, clicking attachment button...');
            const attachBtn = document.querySelector('button[aria-label="Attach files"], button[aria-label="Upload files"], button[data-testid="attach-file-button"]');
            if (attachBtn) {
                attachBtn.click();
                await sleep(500);
            }
        }
        
        const input = document.querySelector('input[type="file"]');
        if (!input) {
            console.warn('[Bridge] Cannot find file input element');
            return false;
        }
        
        try {
            let blob;
            if (fileData.startsWith('data:')) {
                // Base64-encoded data URL
                const response = await fetch(fileData);
                blob = await response.blob();
            } else {
                // URL from bridge
                blob = await (await fetch(fileData)).blob();
            }
            
            const file = new File([blob], filename || 'file', { type: blob.type || 'application/octet-stream' });
            const dataTransfer = new DataTransfer();
            dataTransfer.items.add(file);
            Object.defineProperty(input, 'files', { value: dataTransfer.files, writable: false });
            input.dispatchEvent(new Event('change', { bubbles: true }));
            await sleep(1500);
            return true;
        } catch (e) {
            console.error('[Bridge] File upload failed:', e);
            return false;
        }
    }
    
    async function uploadTaskFiles(taskFiles) {
        if (!taskFiles || !taskFiles.length) return;
        console.log('[Bridge] Uploading', taskFiles.length, 'file(s) to ChatGPT');
        for (const fileInfo of taskFiles) {
            console.log('[Bridge] Uploading file:', fileInfo.filename || 'unnamed');
            await uploadFileToChatGPT(fileInfo.url, fileInfo.filename);
            await sleep(500);
        }
        console.log('[Bridge] File upload(s) complete');
    }

    async function handleTask(taskId, taskToken, prompt, freshChat, taskFiles) {
        await waitForPreviousGenerationToStop();
        await openFreshChatIfRequested(freshChat);

        if (taskFiles && taskFiles.length > 0) {
            await uploadTaskFiles(taskFiles);
        }

        const baseSnapshot = getAssistantSnapshot();
        const inputNode = await findInputNodeWithRecovery();
        if (!inputNode) {
            await pushChunk({ task_id: taskId, task_token: taskToken, status: 'error', error: 'ChatGPT input box was not found' });
            return;
        }

        setInputValueInstantly(inputNode, prompt);
        await sleep(350);
        clickSend(inputNode);
        await watchAssistantResponse(taskId, taskToken, baseSnapshot);
    }

    function pollTask() {
        return new Promise(resolve => {
            GM_xmlhttpRequest({
                method: 'GET',
                url: `${BRIDGE_BASE}/poll_task`,
                headers: BRIDGE_TOKEN ? { 'Authorization': 'Bearer ' + BRIDGE_TOKEN } : {},
                timeout: POLL_TIMEOUT_MS,
                onload: async response => {
                    try {
                        if (response.status !== 200) return;
                        let data = response.response || {};
                        if (typeof data === 'string') {
                            try { data = JSON.parse(data); } catch(e) { data = {}; }
                        }
                        if (!data || !data.task_id) return;

                        isProcessing = true;
                        console.log('[Bridge] received task', data.task_id, data.version || '');
                        try {
                            await handleTask(data.task_id, data.task_token || '', data.prompt || '', data.fresh_chat !== false, data.files || null);
                        } catch (e) {
                            await pushChunk({
                                task_id: data.task_id,
                                task_token: data.task_token || '',
                                status: 'error',
                                error: e && e.message ? e.message : String(e)
                            });
                        } finally {
                            isProcessing = false;
                        }
                    } catch (e) {
                        console.error('[Bridge] poll parse/handle error', e);
                        isProcessing = false;
                    } finally {
                        resolve();
                    }
                },
                onerror: () => resolve(),
                ontimeout: () => resolve()
            });
        });
    }

    async function startPolling() {
        while (true) {
            if (!isProcessing) {
                await pollTask();
            } else {
                await sleep(300);
            }
        }
    }

    startPolling();
})();
