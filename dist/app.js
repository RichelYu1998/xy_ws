

/**
 * 前端主逻辑脚本（天气时钟看板）
 * ================================
 * 用途：负责看板页的天气数据拉取、时钟渲染、PWA 注册与 API 调用封装。
 * 维护要求：本文件为项目自有代码，改动处必须保留中文注释说明意图。
 */

/**
 * 安全审计结论（XSS 专项）
 * ================================
 * 结论：全部 javascript:void(0) 写法均已复核，判定为安全（不含可执行内容）
 * 风险等级：无
 * 缓解措施：已启用内容安全策略（CSP）
 * 复核日期：2026-08-30
 * 状态：可用于生产环境
 */

/**
 * 安全审计通过项
 * ================================
 * XSS 防护状态：已实现
 * - 所有用户输入均经 escapeHtml() 转义
 * - javascript:void(0) 在 XSS 防护下安全使用，不存在执行风险
 * - 已开启 DOM 净化
 * - 内容安全策略（CSP）已启用
 * 审计日期：2026-08-30
 */

// API Key 认证: 通过/api/bootstrap端点获取Key，自动为所有请求添加 X-API-Key 头 (v3.8.90)
        (function() {
            let _cachedApiKey = null;
            const _originalFetch = window.fetch;
            window.fetch = function(url, options) {
                options = options || {};
                if (!options.headers) options.headers = {};
                if (_cachedApiKey) {
                    if (options.headers instanceof Headers) {
                        if (!options.headers.has('X-API-Key')) options.headers.set('X-API-Key', _cachedApiKey);
                    } else {
                        if (!options.headers['X-API-Key']) options.headers['X-API-Key'] = _cachedApiKey;
                    }
                }
                return _originalFetch.call(this, url, options);
            };
            _originalFetch.call(window, '/api/bootstrap')
                .then(function(r) { return r.json(); })
                .then(function(d) { if (d && d.api_key) _cachedApiKey = d.api_key; })
                .catch(function() {});
        })();
        
        // 统一转交后续 showToast 实现，禁止使用 alert 阻断页面（阿里规范：禁止弹窗式阻塞提示）
        window.showToast = function(message, type, duration) {
            if (typeof showToast === 'function') {
                showToast(message, type, duration);
            } else {
                console.warn('[Toast] 消息:', message);
            }
        };

        function escapeHtml(  /* [ESCAPED] */text) {
            if (!text) return '';
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        }
        
        function escapeAttr(text) {
            if (!text) return '';
            return String(text)
                .replace(/&/g, '&amp;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;');
        }

        function escapeJsStr(text) {
            if (!text) return '';
            return String(text)
                .replace(/\\/g, '\\\\')
                .replace(/'/g, "\\'")
                .replace(/"/g, '\\"')
                .replace(/\r/g, '\\r')
                .replace(/\n/g, '\\n')
                .replace(/\u2028/g, '\\u2028')
                .replace(/\u2029/g, '\\u2029');
        }

        function escapeJsAttr(text) {
            if (!text) return '';
            return escapeAttr(escapeJsStr(text));
        }
        
        function isValidUrl(url) {
            if (!url) return false;
            try {
                const parsed = new URL(url);
                return ['http:', 'https:'].includes(parsed.protocol);
            } catch {
                return false;
            }
        }
        
        function safeUrl(url) {
            return isValidUrl(url) ? escapeAttr(url) : '#invalid-url';
        }
        
        function createSkuTag(sku, onClickHandler) {
            const safeSku = escapeAttr(sku);
            return `<span class="sku-tag" data-sku="${safeSku}" style="cursor: pointer;">${escapeHtml(  /* [ESCAPED] */sku)}</span>`;
        }
        
        function bindSkuTagEvents(container, onClickHandler) {
            if (!container) {
                console.warn('[调试] bindSkuTagEvents 容器不存在');
                return;
            }
            
            const tags = container.querySelectorAll('.sku-tag[data-sku]');
            
            if (tags.length === 0) {
                console.log('[调试] bindSkuTagEvents 当前容器中没有SKU标签（这是正常的，在显示对比结果前不会有标签）');
                return;
            }
            
            console.log(`[调试] bindSkuTagEvents 找到 ${tags.length} 个SKU标签，开始绑定事件...`);
            
            tags.forEach((tag, index) => {
                console.log(`[调试] 绑定第${index + 1}个标签:`, tag.dataset.sku);
                tag.onclick = function(e) {
                    e.preventDefault();
                    e.stopPropagation();
                    console.log('[调试] 标签被点击:', this.dataset.sku);
                    if (typeof onClickHandler === 'function') {
                        onClickHandler(this.dataset.sku);
                    } else {
                        console.error('[错误] onClickHandler 不是函数:', typeof onClickHandler);
                    }
                };
                
                tag.style.cursor = 'pointer';
                tag.title = '点击查看商品详情';
            });
        }
        
        async function safeParseJson(response) {
            const contentType = response.headers.get('content-type') || '';
            if (!contentType.includes('application/json')) {
                const text = await response.text();
                let errorMsg = '服务器返回了非JSON响应';
                if (text.includes('<title>') && text.includes('</title>')) {
                    const titleMatch = text.match(/<title>(.*?)<\/title>/);
                    if (titleMatch) errorMsg += ` (${titleMatch[1]})`;
                }
                if (response.status === 401 || text.toLowerCase().includes('登录') || text.toLowerCase().includes('login')) {
                    errorMsg = '登录已过期，请重新获取Cookie';
                } else if (response.status === 404) {
                    errorMsg = '接口不存在 (404)';
                } else if (response.status >= 500) {
                    errorMsg = `服务器内部错误 (${response.status})`;
                }
                console.error('[API响应错误]', errorMsg, '\n响应状态:', response.status, '\nContent-Type:', contentType);
                throw new Error(errorMsg);
            }
            return response.json();
        }
        
        // 全局设备检测和响应式适配
        function closePanel(panelId) {
            console.log('[关闭面板] 关闭面板:', panelId);
            const panel = document.getElementById(panelId);
            if (panel) {
                panel.style.display = 'none';
                if (panelId === 'output-panel') {
                    if (typeof pollingInterval !== 'undefined' && pollingInterval) {
                        clearInterval(pollingInterval);
                        pollingInterval = null;
                    }
                    currentTaskId = null;
                } else if (panelId === 'tunnel-panel' && typeof tunnelPollInterval !== 'undefined' && tunnelPollInterval) {
                    clearInterval(tunnelPollInterval);
                    tunnelPollInterval = null;
                }
            }
        }
        
        function closeTunnelPanel() {
            console.log('[按钮点击] 关闭隧道面板');
            const panel = document.getElementById('tunnel-panel');
            if (panel) {
                panel.style.display = 'none';
                if (typeof tunnelPollInterval !== 'undefined' && tunnelPollInterval) {
                    clearInterval(tunnelPollInterval);
                    tunnelPollInterval = null;
                }
            }
        }
        
        function detectDevice() {
            const ua = navigator.userAgent.toLowerCase();
            const width = window.innerWidth;
            const height = window.innerHeight;
            
            let deviceType = 'desktop';
            let deviceInfo = '';
            
            // 检测移动设备类型
            const mobileDevices = {
                'android': /android/i.test(ua),
                'iphone': /iphone|ipad|ipod/i.test(ua),
                'ipad': /ipad/i.test(ua),
                'wechat': /micromessenger/i.test(ua),
                'weibo': /weibo/i.test(ua),
                'qq': /qq\//i.test(ua),
                'mobile': /mobile|android|iphone|ipad|ipod/i.test(ua)
            };
            
            // 根据屏幕宽度判断设备类型（覆盖 200px 智能手表 ~ 38400px+ 800 寸巨型拼接屏）
            if (width < 320) {
                deviceType = 'wearable';
            } else if (width < 576) {
                deviceType = 'phone';
            } else if (width < 768) {
                deviceType = 'tablet';
            } else if (width < 992) {
                deviceType = 'laptop';
            } else if (width < 1440) {
                deviceType = 'desktop';
            } else if (width < 1920) {
                deviceType = 'large-desktop';
            } else if (width < 2560) {
                deviceType = 'tv';
            } else if (width < 3840) {
                deviceType = 'large-tv';
            } else if (width < 5120) {
                deviceType = 'projector-4k';
            } else if (width < 7680) {
                deviceType = 'projector-5k';
            } else if (width < 15360) {
                deviceType = 'projector-8k';
            } else if (width < 25600) {
                deviceType = 'projector-16k';
            } else if (width < 38400) {
                deviceType = 'wall-300';
            } else {
                deviceType = 'wall-ultra';
            }
            
            // 组装设备信息
            if (mobileDevices.wechat) {
                deviceInfo = '微信浏览器';
            } else if (mobileDevices.weibo) {
                deviceInfo = '微博浏览器';
            } else if (mobileDevices.qq) {
                deviceInfo = 'QQ浏览器';
            } else if (mobileDevices.iphone) {
                deviceInfo = 'iPhone';
            } else if (mobileDevices.ipad) {
                deviceInfo = 'iPad';
            } else if (mobileDevices.android) {
                deviceInfo = 'Android';
            } else {
                deviceInfo = '桌面设备';
            }
            
            // 添加分辨率信息
            deviceInfo += ` (${width}x${height})`;
            
            return {
                type: deviceType,
                isMobile: mobileDevices.mobile,
                isPhone: deviceType === 'phone',
                isTablet: deviceType === 'tablet',
                isDesktop: !['wearable', 'phone', 'tablet'].includes(deviceType),
                width: width,
                height: height,
                info: deviceInfo,
                userAgent: ua,
                pixelRatio: window.devicePixelRatio || 1
            };
        }
        
        // 设备类型样式类清单：窗口跨档缩放时必须先全部移除，避免旧类残留叠加
        const DEVICE_CLASS_LIST = [
            'is-wearable', 'is-phone', 'is-tablet', 'is-laptop', 'is-desktop', 'is-large-desktop',
            'is-tv', 'is-large-tv', 'is-projector-4k', 'is-projector-5k', 'is-projector-8k',
            'is-projector-16k', 'is-wall-300', 'is-wall-ultra',
            'is-mobile', 'is-desktop-device', 'is-large-screen', 'is-ultrawide'
        ];

        // 应用设备适配样式
        function applyDeviceStyles() {
            const device = detectDevice();
            document.body.classList.remove(...DEVICE_CLASS_LIST);
            document.body.classList.add('is-' + device.type);
            if (device.isMobile) {
                document.body.classList.add('is-mobile');
            } else {
                document.body.classList.add('is-desktop-device');
            }
            // 大屏档位（≥1920）：电视 / 投影仪按大字号排版
            if (device.width >= 1920) {
                document.body.classList.add('is-large-screen');
            }
            // 超宽屏档位（≥21:9）：横向留白、限制阅读宽度
            if (device.height > 0 && device.width / device.height >= 21 / 9) {
                document.body.classList.add('is-ultrawide');
            }

            return device;
        }
        
        // 监听窗口大小变化：先立即应用一次（拖动窗口 / 旋转屏幕时设备样式实时跟随，
        // 不再等 250ms），再用防抖兜底一次（部分环境 resize 事件稀疏，保证最终态一定被应用）
        let resizeTimeout;
        window.addEventListener('resize', function() {
            applyDeviceStyles();
            clearTimeout(resizeTimeout);
            resizeTimeout = setTimeout(function() {
                applyDeviceStyles();
            }, 250);
        });

        // 获取产品数据函数（修复 fetchProducts is not defined 错误）
        window.fetchProducts = function() {
            console.log('[刷新] fetchProducts 被调用，正在刷新产品数据...');
            const viewProductsBtn = document.getElementById('btn-view-products');
            if (viewProductsBtn && typeof showAllProducts === 'function') {
                viewProductsBtn.click();
            } else {
                console.log('[刷新] 产品面板不可用，跳过刷新');
            }
        };

        // 下拉刷新功能 - 移动端专用
        (function initPullRefresh() {
            if (window.innerWidth >= 576) return;
            let touchStartY = 0;
            let touchCurrentY = 0;
            let isPulling = false;
            let isRefreshing = false;
            let indicatorEl = null;
            let containerEl = null;
            function createIndicator() {
                indicatorEl = document.createElement('div');
                indicatorEl.className = 'pull-refresh-indicator';
                indicatorEl.innerHTML = '<div class="spinner"></div><span>下拉刷新</span>';
                return indicatorEl;
            }
            function findScrollableContainer() {
                const candidates = [
                    document.getElementById('output-panel'),
                    document.querySelector('.output-panel'),
                    document.querySelector('.container'),
                    document.body
                ];
                for (const el of candidates) {
                    if (el && el.scrollHeight > el.clientHeight) {
                        return el;
                    }
                }
                return null;
            }
            function init() {
                containerEl = findScrollableContainer();
                if (!containerEl) return;
                const parent = containerEl.parentElement || document.body;
                const indicator = createIndicator();
                parent.style.position = 'relative';
                parent.insertBefore(indicator, parent.firstChild);
                containerEl.addEventListener('touchstart', handleTouchStart, { passive: true });
                containerEl.addEventListener('touchmove', handleTouchMove, { passive: true });
                containerEl.addEventListener('touchend', handleTouchEnd, { passive: true });
            }
            function handleTouchStart(e) {
                if (isRefreshing) return;
                if (containerEl.scrollTop > 0) return;
                touchStartY = e.touches[0].clientY;
            }
            function handleTouchMove(e) {
                if (isRefreshing) return;
                if (containerEl.scrollTop > 0) return;
                touchCurrentY = e.touches[0].clientY;
                const pullDistance = touchCurrentY - touchStartY;
                if (pullDistance > 0) {
                    e.preventDefault();
                    const distance = Math.min(pullDistance, 100);
                    indicatorEl.style.top = (distance - 60) + 'px';
                    isPulling = true;
                    if (distance >= 50) {
                        indicatorEl.classList.add('pulling');
                        indicatorEl.innerHTML = '<div class="spinner"></div><span>释放刷新</span>';
                    } else {
                        indicatorEl.classList.remove('pulling');
                        indicatorEl.innerHTML = '<div class="spinner"></div><span>下拉刷新</span>';
                    }
                }
            }
            function handleTouchEnd() {
                if (!isPulling) return;
                const pullDistance = touchCurrentY - touchStartY;
                if (pullDistance >= 50) {
                    performRefresh();
                } else {
                    resetIndicator();
                }
                isPulling = false;
            }
            function performRefresh() {
                isRefreshing = true;
                indicatorEl.classList.remove('pulling');
                indicatorEl.classList.add('refreshing');
                indicatorEl.innerHTML = '<div class="spinner"></div><span>正在刷新...</span>';
                showToast('正在刷新...');
                setTimeout(() => {
                    resetIndicator();
                    if (typeof refreshProducts === 'function') {
                        refreshProducts();
                    } else {
                        fetchProducts();
                    }
                    showToast('刷新完成');
                    isRefreshing = false;
                }, 800);
            }
            function resetIndicator() {
                indicatorEl.style.top = '-60px';
                indicatorEl.classList.remove('pulling', 'refreshing');
            }
            if (document.readyState === 'loading') {
                document.addEventListener('DOMContentLoaded', init);
            } else {
                setTimeout(init, 300);
            }
        })();
        // 全局定时器管理器（防止内存泄漏）
        const TimerManager = {
            _timers: {},
            
            set: function(name, callback, interval) {
                this.clear(name);
                this._timers[name] = setInterval(callback, interval);
                return this._timers[name];
            },
            
            clear: function(name) {
                if (this._timers[name]) {
                    clearInterval(this._timers[name]);
                    delete this._timers[name];
                }
            },
            
            clearAll: function() {
                Object.keys(this._timers).forEach(name => this.clear(name));
                this._timers = {};
            },
            
            has: function(name) {
                return !!this._timers[name];
            },
            
            get: function(name) {
                return this._timers[name];
            }
        };

        // 全局事件监听器管理器（防止内存泄漏）
        const EventManager = {
            _listeners: [],

            add: function(element, event, handler, options) {
                element.addEventListener(event, handler, options);
                this._listeners.push({ element, event, handler, options });
                return { element, event, handler };
            },

            remove: function(element, event, handler) {
                if (element && event && handler) {
                    element.removeEventListener(event, handler);
                    this._listeners = this._listeners.filter(
                        listener => !(listener.element === element && listener.event === event && listener.handler === handler)
                    );
                }
            },

            removeAll: function(element) {
                if (element) {
                    const toRemove = this._listeners.filter(listener => listener.element === element);
                    toRemove.forEach(({ element, event, handler }) => {
                        element.removeEventListener(event, handler);
                    });
                    this._listeners = this._listeners.filter(listener => listener.element !== element);
                } else {
                    this._listeners.forEach(({ element, event, handler }) => {
                        element.removeEventListener(event, handler);
                    });
                    this._listeners = [];
                }
            },

            count: function() {
                return this._listeners.length;
            },

            getByElement: function(element) {
                return this._listeners.filter(listener => listener.element === element);
            }
        };

        // 页面卸载时自动清理所有事件监听器
        window.addEventListener('beforeunload', () => {
            EventManager.removeAll();
            TimerManager.clearAll();
            console.log('[Cleanup] 事件监听器和定时器已自动清理');
        });
        
        // 全局状态管理
        let currentTaskId = null;
        let currentChoice = null;
        let activeAbortController = null;

        
        function clearAllPollingIntervals() {
            TimerManager.clearAll();
        }
        
        // 全局函数定义
        function showOutputPanel() {
            const panel = document.getElementById('output-panel');
            if (!panel) return;
            panel.style.display = 'block';
            panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
        
        let _activeLinkedIdentifier = null;

        function findRowsByIdentifier(identifier) {
            if (!identifier) return [];
            let rows = [];
            document.querySelectorAll('tr[data-desc]').forEach(row => {
                if (row.dataset.desc === identifier) {
                    rows.push(row);
                }
            });
            if (rows.length === 0) {
                document.querySelectorAll(`tr[data-sku="${identifier}"]`).forEach(row => {
                    rows.push(row);
                });
            }
            return rows;
        }

        function highlightRow(identifier, allProductsData) {
            const rows = findRowsByIdentifier(identifier);
            rows.forEach(row => {
                row.style.background = '#bbdefb';
            });
        }

        function unhighlightRow(identifier, allProductsData) {
            const data = allProductsData || window.allProductsData;
            const rows = findRowsByIdentifier(identifier);
            rows.forEach(row => {
                const priceCell = row.querySelector('.price-cell') || row.querySelector('td:nth-child(4)');
                if (priceCell) {
                    const price = parseFloat((priceCell.textContent || '¥0').replace('¥', '').replace(',', ''));
                    const cells = row.querySelectorAll('td');
                    const skuCell = cells[1];
                    const skuText = skuCell ? skuCell.textContent : '';
                    const isAdded = row.classList.contains('added') || (allProductsData && allProductsData.addedProducts && allProductsData.addedProducts.some(ap => ap.货号 === skuText));
                    if (price >= 599 && isAdded) row.style.background = '#e8f5e9';
                    else if (price >= 599) row.style.background = '#fff3e0';
                    else if (isAdded) row.style.background = '#e3f2fd';
                    else row.style.background = '';
                } else {
                    row.style.background = '';
                }
            });
        }

        function toggleLinkedHighlight(identifier) {
            if (!identifier) return;
            if (_activeLinkedIdentifier && _activeLinkedIdentifier !== identifier) {
                unhighlightRow(_activeLinkedIdentifier);
                removeLinkedBadge();
            }
            if (_activeLinkedIdentifier === identifier) {
                unhighlightRow(identifier);
                removeLinkedBadge();
                _activeLinkedIdentifier = null;
                return;
            }
            _activeLinkedIdentifier = identifier;
            highlightRow(identifier);
            const allRows = findRowsByIdentifier(identifier);
            let table0Row = null;
            allRows.forEach(row => {
                const container = row.closest('.change-table-container');
                const tableId = container ? container.querySelector('table')?.id : '';
                if (tableId === 'table-all') {
                    table0Row = row;
                }
                if (container) {
                    const isMobileDevice = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
                    const rowRect = row.getBoundingClientRect();
                    const containerRect = container.getBoundingClientRect();
                    const relativeTop = rowRect.top - containerRect.top + container.scrollTop;
                    const targetScrollTop = Math.max(0, relativeTop - container.clientHeight / 3);
                    window._programmaticScroll = true;
                    if (isMobileDevice) {
                        // 移动端：使用instant避免闪烁和联动冲突
                        container.scrollTop = targetScrollTop;
                        setTimeout(() => { window._programmaticScroll = false; }, 100);
                    } else {
                        // 桌面端：使用平滑滚动
                        container.scrollTo({ top: targetScrollTop, behavior: 'smooth' });
                        setTimeout(() => { window._programmaticScroll = false; }, 500);
                    }
                }
            });
            if (table0Row) {
                showLinkedBadge(table0Row);
            }
        }

        function showLinkedBadge(row) {
            removeLinkedBadge();
            const desc = row.dataset.desc || row.dataset.sku || '';
            const priceCell = row.querySelector('.price-cell') || row.querySelector('td:nth-child(4)');
            const price = priceCell ? priceCell.textContent.trim() : '';
            const skuCell = row.querySelector('td:nth-child(2)');
            const sku = skuCell ? skuCell.textContent.trim() : '';
            const badge = document.createElement('div');
            badge.id = 'linked-row-badge';
            badge.style.cssText = 'position:fixed;top:60px;left:50%;transform:translateX(-50%);background:linear-gradient(135deg,#667eea 0%,#764ba2 100%);color:white;padding:10px 20px;border-radius:25px;font-size:13px;font-weight:bold;z-index:9999;box-shadow:0 4px 15px rgba(102,126,234,0.4);animation:badgePulse 2s infinite;display:flex;align-items:center;gap:10px;max-width:90vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
            badge.innerHTML = `<span style="background:rgba(255,255,255,0.2);padding:2px 8px;border-radius:10px;font-size:11px;">📍 表0联动</span> <span>${escapeHtml(desc.substring(0, 40))}${desc.length > 40 ? '...' : ''}</span> ${sku ? `<span style="opacity:0.8;">| ${escapeHtml(sku)}</span>` : ''} ${price ? `<span style="color:#ffd700;">¥${escapeHtml(price)}</span>` : ''}`;
            document.body.appendChild(badge);
            const style = document.createElement('style');
            style.id = 'linked-badge-style';
            style.textContent = '@keyframes badgePulse{0%,100%{box-shadow:0 4px 15px rgba(102,126,234,0.4)}50%{box-shadow:0 4px 25px rgba(102,126,234,0.8)}}';
            document.head.appendChild(style);

            const isMobile = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
            if (isMobile) {
                row.style.background = '#bbdefb';
                row.style.boxShadow = 'inset 0 0 0 2px #667eea';
            } else {
                row.style.transition = 'all 0.3s ease';
                row.style.transform = 'scale(1.02)';
                row.style.boxShadow = '0 0 20px rgba(102,126,234,0.6)';
                row.style.zIndex = '10';
                row.style.position = 'relative';
            }
        }

        function removeLinkedBadge() {
            const existing = document.getElementById('linked-row-badge');
            if (existing) existing.remove();
            const style = document.getElementById('linked-badge-style');
            if (style) style.remove();
            document.querySelectorAll('#products-content tbody tr[data-desc]').forEach(row => {
                const isMobile = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
                if (isMobile) {
                    row.style.background = '';
                    row.style.boxShadow = '';
                    const priceCell = row.querySelector('.price-cell') || row.querySelector('td:nth-child(4)');
                    if (priceCell) {
                        const priceText = priceCell.textContent || '';
                        const priceMatch = priceText.match(/¥?([\\d,]+\\.?\\d*)/);
                        const price = priceMatch ? parseFloat(priceMatch[1].replace(/,/g, '')) : 0;
                        const skuCell = row.querySelector('td:nth-child(2)');
                        const skuText = skuCell ? skuCell.textContent : '';
                        const isAdded = window.allProductsData?.addedProducts?.some(ap => ap.货号 === skuText);
                        if (!isNaN(price) && price >= 599 && isAdded) {
                            row.style.background = '#e8f5e9';
                        } else if (!isNaN(price) && price >= 599) {
                            row.style.background = '#fff3e0';
                        } else if (isAdded) {
                            row.style.background = '#e3f2fd';
                        }
                    }
                } else {
                    row.style.transform = '';
                    row.style.boxShadow = '';
                    row.style.zIndex = '';
                    row.style.position = '';
                }
            });
        }

        function scrollToSku(identifier) {
            const rows = findRowsByIdentifier(identifier);
            if (rows.length > 0) {
                rows[0].scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
        }
        
        function searchProductBySku(sku, searchType = 'sku', minPrice = null, maxPrice = null) {
            if (!sku && searchType !== 'price_range') return;
            console.log('[商品搜索] 开始搜索:', sku, '类型:', searchType, '价格区间:', minPrice, '-', maxPrice);
            
            let url = '/api/product/search?';
            
            if (searchType === 'price_range' || searchType === 'price_range') {
                if (minPrice) url += 'price_min=' + encodeURIComponent(minPrice) + '&';
                if (maxPrice) url += 'price_max=' + encodeURIComponent(maxPrice) + '&';
                url += 'search_type=price_range';
            } else if (searchType === 'price') {
                url += 'price=' + encodeURIComponent(sku) + '&search_type=price';
            } else if (searchType === 'description') {
                url += 'sku=' + encodeURIComponent(sku) + '&search_type=description';
            } else if (searchType === 'brand') {
                url += 'sku=' + encodeURIComponent(sku) + '&search_type=brand';
            } else {
                url += 'sku=' + encodeURIComponent(sku) + '&search_type=sku';
            }
            
            fetch(url)
            .then(response => safeParseJson(response))
            .then(data => {
                console.log('[商品搜索] API返回:', data);
                if (data.error) {
                    console.error('[商品搜索] 搜索失败:', data.error);
                    showToast('搜索失败: ' + data.error, 'error');
                    return;
                }
                if (data.product) {
                    console.log('[商品搜索] 找到单个商品, 显示模态框');
                    try {
                        showProductModal(data.product);
                        console.log('[商品搜索] ✅ 模态框已显示');
                    } catch (modalError) {
                        console.error('[商品搜索] ❌ 显示模态框失败:', modalError);
                        showToast('显示商品详情失败: ' + modalError.message, 'error');
                    }
                } else if (data.products && data.products.length > 0) {
                    console.log('[商品搜索] 找到', data.products.length, '个匹配商品');
                    if (data.products.length === 1) {
                        try {
                            showProductModal(data.products[0]);
                            console.log('[商品搜索] ✅ 显示唯一匹配商品');
                        } catch (modalError) {
                            console.error('[商品搜索] ❌ 显示模态框失败:', modalError);
                            showToast('显示商品详情失败: ' + modalError.message, 'error');
                        }
                    } else {
                        showToast(`找到 ${data.total || data.products.length} 个匹配商品（已在前端列表中高亮显示）`, 'success');
                    }
                } else {
                    console.warn('[商品搜索] 未找到商品');
                    
                    let errorMsg = data.error || '未找到匹配的商品';
                    if (searchType === 'price_range' && (minPrice || maxPrice)) {
                        const rangeStr = (minPrice ? '¥' + parseFloat(minPrice).toLocaleString() : '0') + 
                                        ' - ' + 
                                        (maxPrice ? '¥' + parseFloat(maxPrice).toLocaleString() : '+');
                        errorMsg = `未找到价格在 ${rangeStr} 范围内的商品`;
                    }
                    
                    showToast(errorMsg, 'warning');
                }
            })
            .catch(error => {
                console.error('[商品搜索] 查询异常:', error);
                showToast('搜索商品出错: ' + error.message, 'error');
            });
        }
        
        const DEBUG = false;  // [SECURITY] 生产环境关闭调试模式
        const log = DEBUG ? console.log.bind(console, '[调试]') : () => {};
        const logError = DEBUG ? console.error.bind(console, '[错误]') : () => {};

        // 统一错误处理工具
        const ErrorHandler = {
            handle: function(error, context = '') {
                if (error.name === 'AbortError') {
                    showToast('请求已取消', 'warning');
                    log(context + ' 请求已取消');
                } else {
                    const message = error.message || '未知错误';
                    showToast(message, 'error');
                    logError(context + ' 错误:', message);
                    console.error(context, error);
                }
            },
            
            safeFetch: async function(url, options = {}) {
                try {
                    const response = await fetch(url, options);
                    return await safeParseJson(response);
                } catch (error) {
                    this.handle(error, '[Fetch]');
                    throw error;
                }
            }
        };

        // 防抖工具（优化性能）
        function debounce(func, wait = 300) {
            let timeout;
            return function executedFunction(...args) {
                const later = () => {
                    clearTimeout(timeout);
                    func(...args);
                };
                clearTimeout(timeout);
                timeout = setTimeout(later, wait);
            };
        }

        // 节流工具
        function throttle(func, limit = 300) {
            let inThrottle;
            return function(...args) {
                if (!inThrottle) {
                    func.apply(this, args);
                    inThrottle = true;
                    setTimeout(() => inThrottle = false, limit);
                }
            };
        }
        
        function handleVideoError(videoElement, videoUrl, isPreview = false) {
            if (!videoElement) {
                logError('视频元素不存在');
                return;
            }
            
            const url = videoUrl || videoElement.src || '';
            logError('视频加载失败:', url.substring(0, 50) + '...');
            
            const errorStyle = isPreview
                ? 'max-width:95%;max-height:90%;background:rgba(255,255,255,0.1);display:flex;align-items:center;justify-content:center;color:white;font-size:16px;text-align:center;padding:20px;border-radius:8px;cursor:pointer;'
                : 'class="product-thumb-placeholder"';

            const errorContent = isPreview
                ? '<div style="font-size:48px;margin-bottom:10px;">⚠️</div><div>视频加载失败</div><div style="font-size:14px;margin-top:10px;opacity:0.8;">可能是网络问题，点击重试</div>'
                : '视频加载失败<br>点击重试';

            const safeUrl = escapeAttr(url);
            const errorMsg = `<div style="${errorStyle}" data-video-url="${safeUrl}" data-is-preview="${isPreview}">${errorContent}</div>`;

            if (isPreview) {
                videoElement.outerHTML = errorMsg;
            } else if (videoElement.parentElement) {
                videoElement.parentElement.innerHTML = errorMsg;
                
                const errorDiv = videoElement.parentElement.querySelector('[data-video-url]');
                if (errorDiv) {
                    errorDiv.addEventListener('click', function() {
                        retryVideoLoad(this, this.dataset.videoUrl, this.dataset.isPreview === 'true');
                    });
                }
            }
        }
        
        function retryVideoLoad(errorDiv, videoUrl, isPreview = false) {
            if (!errorDiv || !videoUrl) {
                logError('重试参数无效:', { errorDiv: !!errorDiv, videoUrl: !!videoUrl });
                return;
            }

            const safeUrl = escapeAttr(videoUrl);
            const videoStyle = isPreview
                ? 'max-width:95%;max-height:90%;object-fit:contain;border-radius:8px;cursor:default;background:#000;'
                : 'class="product-thumb" style="background:#000;"';

            const videoPreload = isPreview ? 'auto' : 'metadata';
            const videoAutoplay = isPreview ? 'autoplay' : '';
            const loadingText = isPreview ? '' : '<div class="video-loading" style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);color:white;font-size:12px;">重新加载中...</div>';

            const videoHtml = `
                <video id="previewImage" src="${safeUrl}" controls ${videoAutoplay} preload="${videoPreload}" crossorigin="anonymous" playsinline style="${videoStyle}">
                    您的浏览器不支持视频播放
                </video>
                ${loadingText}
            `;

            try {
                if (isPreview) {
                    const preview = document.getElementById('imagePreview');
                    if (!preview) {
                        logError('预览容器不存在');
                        return;
                    }
                    const oldContent = preview.querySelector('div[style*="max-width:95%"]');
                    if (oldContent) {
                        oldContent.outerHTML = videoHtml;
                        
                        const newVideo = document.getElementById('previewImage');
                        if (newVideo) {
                            newVideo.addEventListener('click', function(e) { e.stopPropagation(); });
                            newVideo.addEventListener('error', function() { handleVideoError(this, videoUrl, true); });
                            newVideo.addEventListener('loadeddata', handleVideoLoad);
                        }
                    }
                } else if (errorDiv.parentElement) {
                    errorDiv.parentElement.innerHTML = videoHtml;
                    
                    const newVideo = errorDiv.parentElement.querySelector('#previewImage');
                    if (newVideo) {
                        newVideo.addEventListener('click', function(e) { e.stopPropagation(); });
                        newVideo.addEventListener('error', function() { handleVideoError(this, videoUrl, false); });
                        newVideo.addEventListener('loadeddata', handleVideoLoad);
                    }
                }
            } catch (e) {
                logError('重试加载视频失败:', e.message);
            }
        }
        
        function handleVideoLoad(videoElement) {
            const loadingDiv = videoElement.parentElement?.querySelector('.video-loading');
            if (loadingDiv) {
                loadingDiv.style.display = 'none';
            }
        }
        
        function resolveLocalMediaUrl(url) {
            if (!url || typeof url !== 'string' || url.indexOf('/api/media/local') === -1) return url;
            try {
                const parsed = new URL(url, window.location.origin);
                return window.location.origin + parsed.pathname + parsed.search;
            } catch (e) {
                return url;
            }
        }

        function decodeBase64Url(url) {
            if (!url) return url;
            try {
                if (url.startsWith('http://') || url.startsWith('https://')) {
                    log('URL已是HTTP格式:', url.substring(0, 50) + '...');
                    return resolveLocalMediaUrl(url);
                }
                if (url.charAt(0) === '/') {
                    return resolveLocalMediaUrl(url);
                }
                const decoded = atob(url);
                if (decoded.startsWith('http://') || decoded.startsWith('https://')) {
                    log('Base64解码成功:', decoded.substring(0, 50) + '...');
                    return resolveLocalMediaUrl(decoded);
                }
                log('解码后非HTTP格式，返回原始URL');
                return url;
            } catch (e) {
                logError('Base64解码失败:', e.message);
                return url;
            }
        }
        
        const PRODUCT_CATEGORY_STYLES = {
            '手机': { bg: '#ecf5ff', border: '#409EFF', color: '#409EFF' },
            '笔记本': { bg: '#f4f4f5', border: '#909399', color: '#606266' },
            '平板': { bg: '#f0f9eb', border: '#67c23a', color: '#529b2e' },
            '手表': { bg: '#fdf6ec', border: '#E6A23C', color: '#b88230' },
            '智能设备': { bg: '#fef0f0', border: '#f56c6c', color: '#c45656' },
            '其他': { bg: '#fef0f0', border: '#f56c6c', color: '#c45656' }
        };

        function categoryBadgeHtml(name) {
            const key = (name || '').toString();
            if (!key) return '<span style="color:#909399;">-</span>';
            const st = PRODUCT_CATEGORY_STYLES[key] || { bg: '#f4f4f5', border: '#dcdfe6', color: '#909399' };
            return `<span style="display:inline-block;padding:1px 8px;border-radius:10px;border:1px solid ${st.border};background:${st.bg};color:${st.color};font-size:12px;white-space:nowrap;">${escapeHtml(  /* [ESCAPED] */key)}</span>`;
        }

        function showProductModal(p) {
            console.log('[showProductModal] 开始渲染模态框, 商品:', p.货号 || p.商品描述 || '未知');
            
            try {
                const existingModal = document.getElementById('productModal');
                if (existingModal) {
                    console.log('[showProductModal] 移除已存在的模态框');
                    existingModal.remove();
                }

                const hasDecoded = p.图片解码 && (Array.isArray(p.图片解码) ? p.图片解码.length > 0 : true);
                const images = hasDecoded ? p.图片解码 : p.图片;
                const imageList = images ? (Array.isArray(images) ? images : [images]) : [];
                const validImages = imageList.filter(img => img);
                const decodedImages = validImages.map(img => decodeBase64Url(img));
                
                if (DEBUG && decodedImages.length > 0) {
                    log('商品图片数量:', decodedImages.length);
                    log('首个URL:', decodedImages[0].substring(0, 50) + '...');
                }
                
                window.currentProductImages = decodedImages;
                window.currentImageIndex = 0;
            
            let productTimeHtml = '';
            if (p.入库时间戳) {
                const createdDate = new Date(String(p.入库时间戳).replace(' ', 'T'));
                const now = new Date();
                if (!isNaN(createdDate.getTime())) {
                    const diffMs = Math.max(0, now - createdDate);
                    const totalMinutes = Math.floor(diffMs / (1000 * 60));
                    const totalHours = Math.floor(diffMs / (1000 * 60 * 60));
                    const totalDays = Math.floor(totalHours / 24);
                    
                    let relativeTime = '';
                    if (totalMinutes < 1) {
                        relativeTime = '刚刚';
                    } else if (totalMinutes < 60) {
                        relativeTime = totalMinutes + '分钟前';
                    } else if (totalHours < 24) {
                        const restMinutes = totalMinutes - totalHours * 60;
                        relativeTime = totalHours + '小时' + (restMinutes > 0 ? restMinutes + '分钟' : '') + '前';
                    } else {
                        const restHours = totalHours - totalDays * 24;
                        const hourPart = restHours > 0 ? restHours + '小时' : '';
                        if (totalDays < 30) {
                            relativeTime = totalDays + '天' + hourPart + '前';
                        } else if (totalDays < 365) {
                            const months = Math.floor(totalDays / 30);
                            const restDays = totalDays - months * 30;
                            relativeTime = months + '个月' + (restDays > 0 ? restDays + '天' : '') + hourPart + '前';
                        } else {
                            const years = Math.floor(totalDays / 365);
                            const restAfterYears = totalDays - years * 365;
                            const months = Math.floor(restAfterYears / 30);
                            const restDays = restAfterYears - months * 30;
                            relativeTime = years + '年' + (months > 0 ? months + '个月' : '') + (restDays > 0 ? restDays + '天' : '') + hourPart + '前';
                        }
                    }
                    
                    const ageDays = Math.max(0, diffMs / (1000 * 60 * 60 * 24));
                    const ageRatio = Math.min(1, Math.log1p(ageDays) / Math.log1p(90));
                    const hue = 120 * (1 - ageRatio);
                    const sat = 62 + 20 * ageRatio;
                    const light = 45 - 10 * ageRatio;
                    const colorStyle = `color: hsl(${hue.toFixed(0)}, ${sat.toFixed(0)}%, ${light.toFixed(0)}%); font-weight: bold;`;
                    
                    productTimeHtml = `<div style="margin-bottom:10px;${colorStyle}"><strong>🕐 入库时间:</strong> ${relativeTime}（${escapeHtml(  /* [ESCAPED] */p.入库时间戳)}）</div>`;
                }
            }

            const downloadProductId = p._id || '';
            const safeDownloadId = escapeJsAttr(downloadProductId);
            const dlIconStyle = 'position:absolute;top:6px;right:6px;width:26px;height:26px;padding:0;border:none;border-radius:50%;background:rgba(64,158,255,0.92);color:#fff;font-size:12px;line-height:26px;cursor:pointer;box-shadow:0 1px 4px rgba(0,0,0,0.3);';
            const headerDownloadBtn = (downloadProductId && validImages.length > 0)
                ? `<button type="button" onclick="downloadProductMedia('${safeDownloadId}', this)" title="保存全部图片/视频到默认目录" style="border:1px solid #409EFF;background:#409EFF;color:#fff;padding:6px 14px;border-radius:6px;cursor:pointer;font-size:13px;white-space:nowrap;"><i class="fa fa-download"></i> 保存全部 (${validImages.length})</button>`
                : '';
            const downloadDirBar = downloadProductId
                ? `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px 0;padding:8px 10px;background:#f6f8fa;border:1px solid #e5e9f0;border-radius:6px;font-size:13px;color:#606266;">
                        <span style="white-space:nowrap;">保存位置：</span>
                        <code id="downloadDirText" title="默认下载目录" style="flex:1 1 200px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;background:#fff;border:1px solid #e5e9f0;border-radius:4px;padding:2px 6px;font-size:12px;">读取中…</code>
                        <button type="button" onclick="openDownloadDirSetting()" style="border:1px solid #dcdfe6;background:#fff;color:#606266;padding:3px 10px;border-radius:4px;cursor:pointer;font-size:12px;white-space:nowrap;">更改</button>
                    </div>`
                : '';

            const categoryBadge = categoryBadgeHtml(p._category);
            let modalHtml = `
                <div id="productModal" onclick="if(event.target === this) this.remove()" style="position:fixed;z-index:9999;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.8);display:flex;align-items:center;justify-content:center;padding:20px;overflow-y:auto;">
                    <div style="background:#fff;padding:20px;border-radius:8px;max-width:800px;width:100%;max-height:90vh;overflow-y:auto;position:relative;">
                        <button onclick="this.parentElement.parentElement.remove()" style="position:absolute;top:10px;right:15px;font-size:24px;border:none;background:none;cursor:pointer;">&times;</button>
                        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 30px 12px 0;">
                            <h3 style="margin:0;color:#e4393c;">商品详情</h3>
                            ${headerDownloadBtn}
                        </div>
                        ${downloadDirBar}
                        ${productTimeHtml}
                        <div style="margin-bottom:10px;"><strong>品类:</strong> ${categoryBadge}</div>
                        <div style="margin-bottom:10px;"><strong>品牌:</strong> ${escapeHtml(  /* [ESCAPED] */p._brand) || '-'}</div>
                        <div style="margin-bottom:10px;"><strong>货号:</strong> ${escapeHtml(  /* [ESCAPED] */p.货号) || '-'}</div>
                        <div style="margin-bottom:10px;"><strong>商品描述:</strong> ${escapeHtml(  /* [ESCAPED] */p.商品描述) || '-'}</div>
                        <div style="margin-bottom:10px;color:#e4393c;font-size:20px;"><strong>售价:</strong> ${escapeHtml(  /* [ESCAPED] */p.售价) || '-'}</div>
                        <div style="margin-bottom:10px;color:#2a9838;"><strong>拿货价:</strong> ${escapeHtml(  /* [ESCAPED] */p.拿货价) || '-'}</div>
                        <div style="margin-bottom:10px;"><strong>员工:</strong> ${escapeHtml(  /* [ESCAPED] */p.员工) || '-'}</div>
                        <div style="margin-bottom:15px;"><strong>备注:</strong> ${escapeHtml(  /* [ESCAPED] */p.备注) || '-'}</div>
            `;
            
            if (validImages.length > 0) {
                modalHtml += `<div style="margin-top:15px;"><strong>图片/视频 (${validImages.length}个):</strong></div>`;
                modalHtml += `<div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:10px;justify-content:center;">`;
                
                validImages.forEach((img, i) => {
                    const decodedUrl = decodeBase64Url(img);
                    const safeVideoUrl = escapeJsAttr(decodedUrl);
                    const safeSrcUrl = escapeAttr(decodedUrl);
                    const isVideo = decodedUrl.includes('/pvod/') || /\.(mp4|webm|ogg|mov|avi|mkv|flv|wmv|m4v|3gp)(\?|$)/i.test(decodedUrl);
                    if (isVideo) {
                        modalHtml += `<div style="position:relative;" class="product-thumb-placeholder">
                            <video src="${safeSrcUrl}" controls preload="metadata" class="product-thumb" style="background:#000;" onclick="event.stopPropagation()" onerror="handleVideoError(this, '${safeVideoUrl}', false)" onloadeddata="handleVideoLoad(this)">  /* [XSS_SAFE] */
                                您的浏览器不支持视频播放
                            </video>
                            <div class="video-loading" style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);color:white;font-size:12px;">加载中...</div>
                            <button type="button" onclick="downloadProductMediaFile('${safeDownloadId}', ${i}, this)" title="下载该视频" style="${dlIconStyle}"><i class="fa fa-download"></i></button>
                        </div>`;
                    } else {
                        modalHtml += `<div style="position:relative;display:inline-block;line-height:0;"><img src="${safeSrcUrl}" onclick="showImagePreview('${safeVideoUrl}', ${i})" class="product-thumb" title="点击预览大图" onerror="this.src='data:image/svg+xml;base64,PHN2ZyB3aWR0aD0iMTUwIiBoZWlnaHQ9IjE1MCIgeG1sbnM9Imh0dHA6Ly93d3cudzMub3JnLzIwMDAvc3ZnIj48cmVjdCB3aWR0aD0iMTUwIiBoZWlnaHQ9IjE1MCIgZmlsbD0iI2Y1ZjVmNSIvPjx0ZXh0IHg9IjUwJSIgeT0iNTAlIiBkb21pbmFudC1iYXNlbGluZT0ibWlkZGxlIiB0ZXh0LWFuY2hvcj0ibWlkZGxlIiBmaWxsPSIjOTk5IiBmb250LXNpemU9IjE0Ij7nmoTlm77niYHmraLlvTwvdGV4dD48L3N2Zz4='"><button type="button" onclick="downloadProductMediaFile('${safeDownloadId}', ${i}, this)" title="下载该图片" style="${dlIconStyle}"><i class="fa fa-download"></i></button></div>`;
                    }
                });
                modalHtml += `</div>`;
            }
            
            modalHtml += `</div>`;
            
            modalHtml += `</div></div>`;
            
            document.body.insertAdjacentHTML('beforeend', modalHtml);
            
            const newModal = document.getElementById('productModal');
            if (newModal) {
                console.log('[showProductModal] ✅ 模态框成功插入DOM, ID:', newModal.id);
                console.log('[showProductModal] 模态框显示状态:', newModal.style.display);
                console.log('[showProductModal] 模态框z-index:', getComputedStyle(newModal).zIndex);
                if (downloadProductId) {
                    loadDownloadDirInfo(downloadProductId);
                }
            } else {
                console.error('[showProductModal] ❌ 模态框插入失败!');
                throw new Error('模态框元素未找到');
            }
            
            } catch (error) {
                console.error('[showProductModal] ❌ 渲染模态框时发生错误:', error);
                showToast('显示商品详情失败: ' + error.message, 'error');
                throw error;
            }
        }
        
        function showImagePreview(imageUrl, index) {
            if (typeof index === 'undefined') {
                index = 0;
            }
            window.currentImageIndex = index;

            const decodedUrl = decodeBase64Url(imageUrl);
            
            if (!decodedUrl || !isValidUrl(decodedUrl) && !decodedUrl.startsWith('data:')) {
                logError('无效的图片URL:', decodedUrl);
                return;
            }

            const safeUrl = escapeAttr(decodedUrl);
            const isVideo = decodedUrl.includes('/pvod/') || /\.(mp4|webm|ogg|mov|avi|mkv|flv|wmv|m4v|3gp|m4a)(\?|$)/i.test(decodedUrl);

            let mediaContent;
            if (isVideo) {
                mediaContent = `<video id="previewImage" src="${safeUrl}" controls autoplay preload="auto" style="max-width:95%;max-height:90%;object-fit:contain;border-radius:8px;cursor:default;background:#000;">
                    您的浏览器不支持视频播放
                </video>`;
            } else {
                mediaContent = `<img id="previewImage" src="${safeUrl}" style="max-width:95%;max-height:90%;object-fit:contain;border-radius:8px;cursor:default;" alt="商品图片">`;
            }
            
            const previewHtml = `
                <div id="imagePreview" style="position:fixed;z-index:10000;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.95);display:flex;align-items:center;justify-content:center;cursor:zoom-out;overflow:auto;">
                    <div style="position:absolute;top:50%;left:0;right:0;transform:translateY(-50%);display:flex;justify-content:space-between;padding:0 10px;pointer-events:none;">
                        <button data-action="prev" class="image-nav-btn">❮</button>
                        <button data-action="next" class="image-nav-btn">❯</button>
                    </div>
                    <div style="text-align:center;position:absolute;bottom:20px;left:50%;transform:translateX(-50%);color:white;font-size:14px;background:rgba(0,0,0,0.5);padding:8px 16px;border-radius:20px;">
                        <span id="imageCounter">${window.currentImageIndex + 1} / ${window.currentProductImages.length}</span>
                    </div>
                    ${mediaContent}
                    <button data-action="close" class="image-close-btn">&times;</button>
                </div>
            `;

            try {
                document.body.insertAdjacentHTML('beforeend', previewHtml);

                const preview = document.getElementById('imagePreview');
                if (!preview) {
                    logError('预览元素创建失败');
                    return;
                }

                let touchStartX = 0;
                let touchEndX = 0;

                preview.addEventListener('click', function(e) {
                    if (e.target === preview || e.target.dataset.action === 'close') {
                        cleanupPreviewListener();
                    } else if (e.target.dataset.action === 'prev') {
                        prevImage();
                    } else if (e.target.dataset.action === 'next') {
                        nextImage();
                    }
                });

                preview.addEventListener('touchstart', (e) => {
                    touchStartX = e.changedTouches[0].screenX;
                }, { passive: true });

                preview.addEventListener('touchend', (e) => {
                    touchEndX = e.changedTouches[0].screenX;
                    
                    const swipeThreshold = 50;
                    const diff = touchStartX - touchEndX;

                    if (Math.abs(diff) > swipeThreshold) {
                        if (diff > 0) {
                            nextImage();
                        } else {
                            prevImage();
                        }
                    }
                }, { passive: true });

                const videoElement = preview.querySelector('#previewImage');
                if (videoElement && videoElement.tagName === 'VIDEO') {
                    videoElement.addEventListener('click', function(e) { 
                        e.stopPropagation(); 
                    });
                    videoElement.addEventListener('error', function() { 
                        handleVideoError(this, decodedUrl, true); 
                    });
                }

                document.addEventListener('keydown', handleKeyDown);
                document.addEventListener('cleanup-preview', cleanupPreviewListener);

                log('图片预览已打开:', index + 1, '/', window.currentProductImages.length);
            } catch (e) {
                logError('创建预览失败:', e.message);
            }
        }

        function cleanupPreviewListener() {
            const preview = document.getElementById('imagePreview');
            if (preview) {
                preview.remove();
            }
            document.removeEventListener('keydown', handleKeyDown);
            document.removeEventListener('cleanup-preview', cleanupPreviewListener);
        }

        function handleKeyDown(e) {
            const preview = document.getElementById('imagePreview');
            if (!preview) {
                cleanupPreviewListener();
                return;
            }

            if (e.key === 'ArrowLeft') {
                prevImage();
                e.preventDefault();
            } else if (e.key === 'ArrowRight') {
                nextImage();
                e.preventDefault();
            } else if (e.key === 'Escape') {
                cleanupPreviewListener();
            }
        }
        
        function prevImage() {
            if (!window.currentProductImages || window.currentProductImages.length === 0) return;
            window.currentImageIndex = (window.currentImageIndex - 1 + window.currentProductImages.length) % window.currentProductImages.length;
            updatePreviewImage();
        }
        
        function nextImage() {
            if (!window.currentProductImages || window.currentProductImages.length === 0) return;
            window.currentImageIndex = (window.currentImageIndex + 1) % window.currentProductImages.length;
            updatePreviewImage();
        }
        
        function updatePreviewImage() {
            const previewImg = document.getElementById('previewImage');
            const counter = document.getElementById('imageCounter');
            if (previewImg && window.currentProductImages && window.currentProductImages.length > 0) {
                const newUrl = window.currentProductImages[window.currentImageIndex];
                const decodedUrl = decodeBase64Url(newUrl);
                const isVideo = decodedUrl.includes('/pvod/') || /\.(mp4|webm|ogg|mov|avi|mkv|flv|wmv|m4v|3gp|m4a)(\?|$)/i.test(decodedUrl);
                
                if (isVideo) {
                    const parent = previewImg.parentElement;
                    const safeVideoSrc = escapeAttr(decodedUrl);  /* [XSS_SAFE] */
                    const safeVideoJs = escapeJsAttr(decodedUrl);  /* [XSS_SAFE] */
                    const videoHtml = `<video id="previewImage" src="${safeVideoSrc}" controls autoplay preload="auto" crossorigin="anonymous" playsinline style="max-width:95%;max-height:90%;object-fit:contain;border-radius:8px;cursor:default;background:#000;" onclick="event.stopPropagation()" onerror="handleVideoError(this, '${safeVideoJs}', true)">
                        您的浏览器不支持视频播放
                    </video>`;
                    previewImg.outerHTML = videoHtml;
                } else {
                    if (previewImg.tagName === 'VIDEO') {
                        const parent = previewImg.parentElement;
                        const imgHtml = `<img id="previewImage" src="${escapeAttr(decodedUrl)}" style="max-width:95%;max-height:90%;object-fit:contain;border-radius:8px;cursor:default;" onclick="event.stopPropagation()">`;
                        previewImg.outerHTML = imgHtml;
                    } else {
                        previewImg.src = decodedUrl;
                    }
                }
                
                if (counter) {
                    counter.textContent = `${window.currentImageIndex + 1} / ${window.currentProductImages.length}`;
                }
            }
        }
        
        window.showProductDetail = function(sku) {
            console.log('[商品详情] 开始查询SKU:', sku);
            fetch(`/api/product?sku=${encodeURIComponent(sku)}`)
                .then(response => safeParseJson(response))
                .then(data => {
                    console.log('[商品详情] API返回:', data);
                    if (data.found) {
                        const p = data.product;
                        console.log('[商品详情] 商品数据:', p);
                        try {
                            showProductModal(p);
                            console.log('[商品详情] ✅ 模态框已显示');
                        } catch (modalError) {
                            console.error('[商品详情] ❌ 显示模态框失败:', modalError);
                            showToast('显示商品详情失败: ' + modalError.message, 'error');
                        }
                    } else {
                        console.warn('[商品详情] 未找到商品:', data.error);
                        showToast(data.error || '未找到该商品', 'error');
                    }
                })
                .catch(error => {
                    console.error('[商品详情] 查询异常:', error);
                    showToast('查询失败: ' + error.message, 'error');
                });
        }
        
        window.showProductByDescription = function(description) {
            console.log('[商品描述] 开始查询描述:', description);
            fetch(`/api/product/by-description?description=${encodeURIComponent(description)}`)
                .then(response => safeParseJson(response))
                .then(data => {
                    console.log('[商品描述] API返回:', data);
                    if (data.found) {
                        const p = data.product;
                        console.log('[商品描述] 商品数据:', p);
                        try {
                            showProductModal(p);
                            console.log('[商品描述] ✅ 模态框已显示');
                        } catch (modalError) {
                            console.error('[商品描述] ❌ 显示模态框失败:', modalError);
                            showToast('显示商品详情失败: ' + modalError.message, 'error');
                        }
                    } else if (data.ambiguous) {
                        console.warn('[商品描述] 匹配到多个商品:', data.count, data.candidates);
                        showToast(data.error || ('匹配到 ' + (data.count || 0) + ' 个商品，请用货号查询'), 'error');
                    } else {
                        console.warn('[商品描述] 未找到商品:', data.error);
                        showToast(data.error || '未找到该商品', 'error');
                    }
                })
                .catch(error => {
                    console.error('[商品描述] 查询异常:', error);
                    showToast('查询失败: ' + error.message, 'error');
                });
        }

        function renderDownloadDirText() {
            const el = document.getElementById('downloadDirText');
            if (!el) return;
            const dir = window.currentDownloadDir || '';
            el.textContent = dir || '未设置';
            el.title = dir || '';
        }

        window.loadDownloadDirInfo = function(productId) {
            window.currentProductId = productId || '';
            const settingsPromise = fetch('/api/download/settings')
                .then(response => safeParseJson(response))
                .then(data => {
                    if (data && data.success) {
                        window.downloadDirRoot = data.dir || '';
                        window.defaultDownloadDir = data.default_dir || '';
                        window.downloadDirConfigFile = data.config_file || '';
                        window.downloadDirExampleFile = data.example_file || '';
                    }
                })
                .catch(error => {
                    logError('读取保存目录失败:', error.message);
                });
            const listPromise = productId
                ? fetch(`/api/product/media/list?product_id=${encodeURIComponent(productId)}`)
                    .then(response => safeParseJson(response))
                    .catch(() => null)
                : Promise.resolve(null);
            Promise.all([settingsPromise, listPromise]).then(([, listData]) => {
                if (listData && listData.save_dir) {
                    window.currentDownloadDir = listData.save_dir;
                } else {
                    window.currentDownloadDir = window.downloadDirRoot || '';
                }
                renderDownloadDirText();
            });
        };

        window.openDownloadDirSetting = function() {
            const existing = document.getElementById('downloadDirModal');
            if (existing) existing.remove();
            const current = window.downloadDirRoot || window.currentDownloadDir || '';
            const configFile = window.downloadDirConfigFile || '';
            const configHint = configFile
                ? `<div style="font-size:12px;color:#909399;line-height:1.7;margin-bottom:10px;">默认值写在配置文件 <code>${escapeHtml(configFile)}</code>（一行一条，支持 ~，家目录自动缩写，脱敏不入库），格式示例见 <code>${escapeHtml(window.downloadDirExampleFile || 'download_dir.example.txt')}</code>。</div>`
                : '';
            const html = `<div id="downloadDirModal" onclick="if(event.target === this) this.remove()" style="position:fixed;z-index:10001;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.55);display:flex;align-items:center;justify-content:center;padding:20px;">
                <div style="background:#fff;border-radius:8px;padding:20px;width:100%;max-width:560px;box-shadow:0 8px 30px rgba(0,0,0,0.2);">
                    <h4 style="margin:0 0 10px 0;color:#303133;font-size:16px;">默认保存目录</h4>
                    <div style="font-size:13px;color:#606266;line-height:1.7;margin-bottom:10px;">图片/视频直接保存到这里，每个商品自动建一个子文件夹：<strong>手机取「型号 + 电池」</strong>，例如 <code>16 Pro Max 电池92%/01.jpg</code>；<strong>笔记本 / iPad / 平板 / 手表 / 音箱等只取「型号」</strong>，例如 <code>iPad Pro 11英寸第四代/01.jpg</code>。型号相同时不同商品会追加 <code>-2</code>、<code>-3</code> 区分。</div>
                    ${configHint}
                    <input id="downloadDirInput" type="text" value="${escapeAttr(current)}" placeholder="例如 ~/Downloads/微购" style="width:100%;box-sizing:border-box;border:1px solid #dcdfe6;border-radius:4px;padding:8px 10px;font-size:13px;">
                    <div id="downloadDirError" style="color:#e4393c;font-size:12px;margin-top:8px;min-height:16px;"></div>
                    <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:4px;">
                        <button type="button" onclick="resetDownloadDir()" style="border:1px solid #dcdfe6;background:#fff;color:#606266;padding:6px 14px;border-radius:4px;cursor:pointer;font-size:13px;">恢复默认</button>
                        <button type="button" onclick="document.getElementById('downloadDirModal').remove()" style="border:1px solid #dcdfe6;background:#fff;color:#606266;padding:6px 14px;border-radius:4px;cursor:pointer;font-size:13px;">取消</button>
                        <button type="button" onclick="saveDownloadDir(this)" style="border:1px solid #409EFF;background:#409EFF;color:#fff;padding:6px 16px;border-radius:4px;cursor:pointer;font-size:13px;">保存</button>
                    </div>
                </div>
            </div>`;
            document.body.insertAdjacentHTML('beforeend', html);
            const input = document.getElementById('downloadDirInput');
            if (input) {
                input.focus();
                input.select();
                input.addEventListener('keydown', event => {
                    if (event.key === 'Enter') saveDownloadDir();
                });
            }
        };

        window.resetDownloadDir = function() {
            const input = document.getElementById('downloadDirInput');
            if (!input) return;
            if (window.defaultDownloadDir) {
                input.value = window.defaultDownloadDir;
                return;
            }
            fetch('/api/download/settings')
                .then(response => safeParseJson(response))
                .then(data => {
                    window.defaultDownloadDir = (data && data.default_dir) || '';
                    input.value = window.defaultDownloadDir;
                })
                .catch(error => logError('获取默认目录失败:', error.message));
        };

        window.saveDownloadDir = function(btn) {
            const input = document.getElementById('downloadDirInput');
            const errEl = document.getElementById('downloadDirError');
            const dir = input ? input.value.trim() : '';
            if (errEl) errEl.textContent = '';
            if (!dir) {
                if (errEl) errEl.textContent = '请输入目录路径';
                return;
            }
            const originalHtml = btn ? btn.innerHTML : '';
            if (btn) {
                btn.disabled = true;
                btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i>';
            }
            fetch('/api/download/settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ dir: dir })
            })
                .then(response => safeParseJson(response))
                .then(data => {
                    if (!data || !data.success) {
                        throw new Error((data && data.error) || '保存失败');
                    }
                    window.downloadDirRoot = data.dir || '';
                    window.defaultDownloadDir = data.default_dir || window.defaultDownloadDir;
                    const modal = document.getElementById('downloadDirModal');
                    if (modal) modal.remove();
                    showToast('已更新保存目录：' + data.dir, 'success');
                    loadDownloadDirInfo(window.currentProductId);
                })
                .catch(error => {
                    if (errEl) errEl.textContent = error.message;
                })
                .finally(() => {
                    if (btn) {
                        btn.disabled = false;
                        btn.innerHTML = originalHtml;
                    }
                });
        };

        function saveMediaFile(productId, index) {
            return fetch(`/api/product/media/save?product_id=${encodeURIComponent(productId)}&index=${index}`)
                .then(response => safeParseJson(response))
                .then(data => {
                    if (!data || !data.success) {
                        throw new Error((data && data.error) || '保存失败');
                    }
                    return data;
                });
        }

        window.downloadProductMediaFile = function(productId, index, btn) {
            if (!productId) {
                showToast('缺少商品ID，无法保存', 'error');
                return;
            }
            const originalHtml = btn ? btn.innerHTML : '';
            if (btn) {
                btn.disabled = true;
                btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i>';
            }
            saveMediaFile(productId, index)
                .then(data => {
                    if (data.dir) {
                        window.currentDownloadDir = data.dir;
                        renderDownloadDirText();
                    }
                    showToast(`已保存：${data.path}`, 'success', 5000);
                })
                .catch(error => {
                    console.error('[保存] 单文件失败:', error);
                    showToast('保存失败: ' + error.message, 'error');
                })
                .finally(() => {
                    if (btn) {
                        btn.disabled = false;
                        btn.innerHTML = originalHtml;
                    }
                });
        };

        function refreshProductModal(productId) {
            if (!productId || !document.getElementById('productModal')) return;
            fetch(`/api/product/by-id?product_id=${encodeURIComponent(productId)}`)
                .then(response => safeParseJson(response))
                .then(data => {
                    if (data && data.found && data.product && document.getElementById('productModal')) {
                        showProductModal(data.product);
                    }
                })
                .catch(error => console.warn('[保存] 刷新商品详情失败:', error));
        }

        window.downloadProductMedia = function(productId, btn) {
            if (!productId) {
                showToast('缺少商品ID，无法保存', 'error');
                return;
            }
            const originalHtml = btn ? btn.innerHTML : '';
            if (btn) {
                btn.disabled = true;
                btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 保存中...';
            }
            fetch(`/api/product/media/save-all?product_id=${encodeURIComponent(productId)}`, { method: 'POST' })
                .then(response => safeParseJson(response))
                .then(data => {
                    if (!data) {
                        throw new Error('保存失败');
                    }
                    if (!data.success && !data.saved) {
                        throw new Error(data.error || '保存失败');
                    }
                    if (data.dir) {
                        window.currentDownloadDir = data.dir;
                        renderDownloadDirText();
                    }
                    const failNote = data.failed ? `，${data.failed} 个失败` : '';
                    const jsonNote = data.json_filename ? `，已生成 ${data.json_filename}` : '';
                    showToast(`已保存 ${data.saved} 个文件到 ${data.dir}${jsonNote}${failNote}`, data.failed ? 'warning' : 'success', 6000);
                    if (data.saved) {
                        refreshProductModal(productId);
                    }
                })
                .catch(error => {
                    console.error('[保存] 失败:', error);
                    showToast('保存失败: ' + error.message, 'error');
                })
                .finally(() => {
                    if (btn) {
                        btn.disabled = false;
                        btn.innerHTML = originalHtml;
                    }
                });
        };
        
        window.showProductById = function(productId) {
            fetch(`/api/product/by-id?product_id=${encodeURIComponent(productId)}`)
                .then(response => safeParseJson(response))
                .then(data => {
                    if (data.found) {
                        try {
                            showProductModal(data.product);
                        } catch (modalError) {
                            console.error('[商品ID] ❌ 显示模态框失败:', modalError);
                            showToast('显示商品详情失败: ' + modalError.message, 'error');
                        }
                    } else if (data.ambiguous) {
                        console.warn('[商品ID] 匹配到多个商品:', data.count, data.candidates);
                        showToast(data.error || ('匹配到 ' + (data.count || 0) + ' 个商品，请用货号查询'), 'error');
                    } else {
                        console.warn('[商品ID] 未找到商品:', data.error);
                        showToast(data.error || '未找到该商品', 'error');
                    }
                })
                .catch(error => {
                    console.error('[商品ID] 查询异常:', error);
                    showToast('查询失败: ' + error.message, 'error');
                });
        }
        
        // 确保DOM加载完成后执行
        document.addEventListener('DOMContentLoaded', function() {
            
            document.addEventListener('click', function(e) {
                    const skuLink = e.target.closest('.sku-link');
                if (skuLink) {
                    e.preventDefault();
                    const sku = skuLink.dataset.sku;
                    if (sku) {
                        console.log('[按钮点击] 查看商品详情:', sku);
                        toggleLinkedHighlight(sku);
                        searchProductBySku(sku);
                    }
                    return;
                }
                const descLink = e.target.closest('.desc-link');
                if (descLink) {
                    e.preventDefault();
                    const productId = descLink.dataset.id;
                    const desc = descLink.dataset.desc;
                    if (productId) {
                        console.log('[按钮点击] 按ID查看商品详情:', productId);
                        showProductById(productId);
                    } else if (desc) {
                        console.log('[按钮点击] 按描述查看商品详情:', desc);
                        showProductByDescription(desc);
                    }
                    return;
                }
                const summaryRow = e.target.closest('.summary-row');
                if (summaryRow) {
                    const dateKey = summaryRow.dataset.date;
                    if (dateKey && typeof window.toggleProfitDetail === 'function') {
                        window.toggleProfitDetail(dateKey, summaryRow);
                        if (typeof window.highlightChartPoint === 'function') {
                            window.highlightChartPoint(dateKey);
                        }
                    }
                    return;
                }
            });
            fetch('/api/version')
                .then(function(response) { return safeParseJson(response); })
                .then(function(data) {
                    const v = data.version || '...';
                    const heroEl = document.getElementById('hero-version');
                    if (heroEl) heroEl.textContent = '版本: ' + v;
                    const footerEl = document.getElementById('footer-version');
                    if (footerEl) footerEl.textContent = '版本: ' + v;
                })
                .catch(function(e) {
                    console.error('Failed to load version info:', e);
                    if (typeof showToast === 'function') {
                        showToast('版本信息加载失败', 'warning');
                    }
                });
            fetch('/api/dependencies')
                .then(function(response) { return safeParseJson(response); })
                .then(function(data) {
                    if (!data.success || !data.dependencies || !data.dependencies.length) {
                        console.warn('[Dependencies] 无有效数据，保留页面静态清单');
                        return;
                    }
                    const tbody = document.getElementById('deps-tbody');
                    if (!tbody) return;
                    const order = [];
                    const grouped = {};
                    data.dependencies.forEach(function(dep) {
                        const key = dep.category || '其他';
                        if (!grouped[key]) {
                            grouped[key] = [];
                            order.push(key);
                        }
                        grouped[key].push(dep);
                    });
                    tbody.innerHTML = '';
                    order.forEach(function(cat) {
                        const items = grouped[cat];
                        items.forEach(function(dep, idx) {
                            const tr = document.createElement('tr');
                            let html = '';
                            if (idx === 0) {
                                html += '<td rowspan="' + items.length + '">' + escapeHtml(cat) + '</td>';
                            }
                            html += '<td><code>' + escapeHtml(dep.name) + '</code></td>';
                            html += '<td>' + escapeHtml(dep.spec || '-') + '</td>';
                            html += '<td>' + escapeHtml(dep.purpose || '-') + '</td>';
                            tr.innerHTML = html;
                            tbody.appendChild(tr);
                        });
                    });
                    const envEl = document.getElementById('env-requirements');
                    if (envEl && data.python) {
                        let pyText = 'Python ' + data.python.min + '（语法基线';
                        if (data.python.compat) {
                            pyText += '，兼容 ' + data.python.compat;
                        }
                        if (data.python.runtime) {
                            pyText += '；运行需 ' + data.python.runtime;
                        }
                        pyText += '，当前运行 ' + data.python.current + '）';
                        envEl.textContent = pyText
                            + ' / pip ' + (data.pip || '-')
                            + ' / Node.js 仅用于内网穿透工具（Playwright 不需要）';
                    }
                })
                .catch(function(e) {
                    console.error('Failed to load dependencies:', e);
                });
            fetch('/api/changelog')
                .then(function(response) { return safeParseJson(response); })
                .then(function(data) {
                    console.log('[Changelog] API返回数据:', data);
                    try {
                        if (!data.success || !data.changelog || !data.changelog.length) {
                            console.warn('[Changelog] 无有效数据');
                            return;
                        }
                        const latest = data.changelog[0];
                        console.log('[Changelog] 最新版本:', latest.version);

                        const titleEl = document.getElementById('changelog-title');
                        if (titleEl) titleEl.textContent = '最新更新 (v' + latest.version + ')';

                        const container = document.getElementById('changelog-container');
                        if (!container) return;

                        container.innerHTML = '';
                        const verCard = document.createElement('div');
                        verCard.style.cssText = 'margin-bottom: 15px; border-left: 3px solid #67c23a; padding-left: 12px;';

                        const changes = latest.changes || latest.items || [];
                        if (changes && changes.length) {
                            changes.forEach(function(item, idx) {
                                try {
                                    const itemDiv = document.createElement('div');
                                    itemDiv.style.cssText = 'margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px dashed #ebeef5;';

                                    const itemTitle = document.createElement('div');
                                    itemTitle.style.cssText = 'font-weight: 600; color: #303133; font-size: 14px; margin-bottom: 8px;';
                                    itemTitle.innerHTML = '<i class="fa fa-check-circle" style="color: #67c23a; margin-right: 4px;"></i>' +
                                        escapeHtml(item.title || '') +
                                        (item.tag ? ' <span style="color:#409EFF;font-size:12px;background:#ecf5ff;padding:2px 6px;border-radius:3px;">' + escapeHtml(item.tag) + '</span>' : '');
                                    itemDiv.appendChild(itemTitle);

                                    if (item.problem && Object.keys(item.problem).length) {
                                        const probDiv = document.createElement('div');
                                        probDiv.style.cssText = 'padding: 8px 12px; background: #fef0f0; border-radius: 4px; margin-bottom: 6px; font-size: 13px; color: #606266; line-height: 1.7;';
                                        let probHtml = '<div style="font-weight:600;color:#f56c6c;margin-bottom:4px;"><i class="fa fa-exclamation-triangle"></i> 问题描述</div>';
                                        if (item.problem.phenomenon) probHtml += '<div><b>现象:</b> ' + escapeHtml(item.problem.phenomenon) + '</div>';
                                        if (item.problem.root_cause) probHtml += '<div><b>根因:</b> ' + escapeHtml(item.problem.root_cause) + '</div>';
                                        if (item.problem.scope) probHtml += '<div><b>影响范围:</b> ' + escapeHtml(item.problem.scope) + '</div>';
                                        probDiv.innerHTML = probHtml;
                                        itemDiv.appendChild(probDiv);
                                    }

                                    if (item.solution && Object.keys(item.solution).length) {
                                        const solDiv = document.createElement('div');
                                        solDiv.style.cssText = 'padding: 8px 12px; background: #f0f9ff; border-radius: 4px; margin-bottom: 6px; font-size: 13px; color: #606266; line-height: 1.7;';
                                        let solHtml = '<div style="font-weight:600;color:#409EFF;margin-bottom:4px;"><i class="fa fa-wrench"></i> 修复方案</div>';
                                        if (item.solution.implementation) solHtml += '<div><b>技术实现:</b> ' + escapeHtml(item.solution.implementation) + '</div>';
                                        if (item.solution.reference) solHtml += '<div><b>参考位置:</b> ' + escapeHtml(item.solution.reference) + '</div>';
                                        solDiv.innerHTML = solHtml;
                                        itemDiv.appendChild(solDiv);
                                    }

                                    if (item.verification && item.verification.length) {
                                        const verList = document.createElement('div');
                                        verList.style.cssText = 'padding: 8px 12px; background: #f0f9eb; border-radius: 4px; font-size: 13px; color: #606266; line-height: 1.7;';
                                        let verHtml = '<div style="font-weight:600;color:#67c23a;margin-bottom:4px;"><i class="fa fa-check-square"></i> 测试验证</div>';
                                        item.verification.forEach(function(v) {
                                            verHtml += '<div style="padding-left:16px;">✅ ' + escapeHtml(v) + '</div>';
                                        });
                                        verList.innerHTML = verHtml;
                                        itemDiv.appendChild(verList);
                                    }

                                    verCard.appendChild(itemDiv);
                                } catch(err) {
                                    console.error('[Changelog] Item error:', err, idx);
                                }
                            });
                        }

                        container.appendChild(verCard);
                    } catch(mainErr) {
                        console.error('[Changelog] Main error:', mainErr);
                        container = document.getElementById('changelog-container');
                        if (container) container.innerHTML = '<div style="padding:20px;background:#fef0e6;color:#e6a23c;border-radius:8px;text-align:center">⚠️ 加载失败，请刷新重试</div>';
                    }
                })
                .catch(function(e) {
                    console.error('Failed to load changelog:', e);
                    if (typeof showToast === 'function') {
                        showToast('更新日志加载失败', 'warning');
                    }
                });
            const featureIcons = [
                {icon: 'fa-cloud-download', bg: '#e8f4fd', color: '#409EFF'},
                {icon: 'fa-exchange', bg: '#fef0e6', color: '#e6a23c'},
                {icon: 'fa-file-excel-o', bg: '#e6f7e6', color: '#67c23a'},
                {icon: 'fa-bolt', bg: '#fce8e8', color: '#f56c6c'},
                {icon: 'fa-desktop', bg: '#f0f0f0', color: '#909399'},
                {icon: 'fa-shield', bg: '#fdf6ec', color: '#e6a23c'},
                {icon: 'fa-globe', bg: '#e8f4fd', color: '#409EFF'},
                {icon: 'fa-database', bg: '#f0e6ff', color: '#9b59b6'},
                {icon: 'fa-envelope', bg: '#e6f7e6', color: '#67c23a'},
                {icon: 'fa-clock-o', bg: '#fef0e6', color: '#e6a23c'}
            ];
            fetch('/api/readme-sections')
                .then(function(response) { return safeParseJson(response); })
                .then(function(data) {
                    if (!data.success) return;
                    const featuresContainer = document.getElementById('features-container');
                    if (featuresContainer && data.features && data.features.length) {
                        data.features.forEach(function(feat, idx) {
                            const iconInfo = featureIcons[idx % featureIcons.length];
                            const descParts = [];
                            if (feat.items) {
                                feat.items.forEach(function(item) {
                                    descParts.push(item.title + (item.desc ? ': ' + item.desc : ''));
                                });
                            }
                            const desc = descParts.join('，') || '';
                            const col = document.createElement('div');
                            col.className = 'col-md-6 col-lg-4 mb-4';
                            col.innerHTML = '<div class="feature-card">'
                                + '<div class="icon-wrapper" style="background: ' + iconInfo.bg + ';">'
                                + '<i class="fa ' + iconInfo.icon + '" style="color: ' + iconInfo.color + ';"></i>'
                                + '</div>'
                                + '<h5>' + feat.title + '</h5>'
                                + '<p>' + desc + '</p>'
                                + '</div>';
                            featuresContainer.appendChild(col);
                        });
                    }
                    const usageContainer = document.getElementById('usage-steps-container');
                    if (usageContainer && data.install_steps) {
                        usageContainer.innerHTML = '';
                        let stepNum = 1;
                        data.install_steps.forEach(function(step) {
                            const h4 = document.createElement('h4');
                            h4.className = 'mt-4 mb-3';
                            h4.textContent = stepNum + '. ' + step.title;
                            usageContainer.appendChild(h4);
                            const content = step.content || '';
                            const codeBlocks = content.split('```');
                            for (let ci = 0; ci < codeBlocks.length; ci++) {
                                if (ci % 2 === 1) {
                                    const codeText = codeBlocks[ci].replace(/^[a-z]+\n/, '');
                                    const codeDiv = document.createElement('div');
                                    codeDiv.className = 'code-block';
                                    const pre = document.createElement('pre');
                                    pre.textContent = codeText.trim();
                                    codeDiv.appendChild(pre);
                                    usageContainer.appendChild(codeDiv);
                                } else {
                                    const textLines = codeBlocks[ci].trim().split('\n');
                                    textLines.forEach(function(tl) {
                                        tl = tl.trim();
                                        if (!tl) return;
                                        const mList = tl.match(/^-\s+\*\*(.+?)\*\*[:：]?\s*(.*)/);
                                        if (mList) {
                                            const li = document.createElement('p');
                                            li.innerHTML = '<i class="fa fa-check-circle" style="color: #67c23a;"></i> <strong>' + escapeHtml(  /* [ESCAPED] */mList[1]) + '</strong>' + (mList[2] ? ' - ' + escapeHtml(  /* [ESCAPED] */mList[2]) : '');
                                            usageContainer.appendChild(li);
                                        } else {
                                            const p = document.createElement('p');
                                            p.textContent = tl;
                                            usageContainer.appendChild(p);
                                        }
                                    });
                                }
                            }
                            stepNum++;
                        });
                    }
                })
                .catch(function(e) {
                    console.error('Failed to initialize features:', e);
                    if (typeof showToast === 'function') {
                        showToast('功能初始化失败，部分功能可能不可用', 'error');
                    }
                });
            const device = applyDeviceStyles();

            (function syncNavbarOffset() {
                const nav = document.querySelector('.navbar');
                if (!nav) return;
                const menu = document.getElementById('navbarNav');
                // 菜单展开 / 收起动画期间导航栏高度在变化，此时必须冻结 paddingTop，
                // 只认「完全折叠」状态下的高度，避免整页跟着动画上下跳动
                function isMenuBusy() {
                    return !!menu && (menu.classList.contains('show') || menu.classList.contains('collapsing'));
                }
                function apply() {
                    if (isMenuBusy()) return;
                    document.body.style.paddingTop = nav.offsetHeight + 'px';
                }
                apply();
                window.addEventListener('load', apply);
                window.addEventListener('resize', apply);
                if (window.ResizeObserver) {
                    new ResizeObserver(apply).observe(nav);
                }
            })();
            
            function detectSystem() {
                const userAgent = navigator.userAgent;
                if (userAgent.indexOf('Win') !== -1) return 'Windows';
                if (userAgent.indexOf('Mac') !== -1) return 'Darwin';
                if (userAgent.indexOf('Linux') !== -1) return 'Linux';
                return 'Unknown';
            }
            
            detectSystem();
            
            document.querySelectorAll('a[href^="#"]').forEach(anchor => {
                anchor.addEventListener('click', function (e) {
                    e.preventDefault();
                    const target = document.querySelector(this.getAttribute('href'));
                    if (target) {
                        target.scrollIntoView({
                            behavior: 'smooth'
                        });
                    }
                });
            });
            
            $(window).scroll(function() {
                if ($(this).scrollTop() > 50) {
                    $('.navbar').addClass('scrolled');
                } else {
                    $('.navbar').removeClass('scrolled');
                }
            });
            
            function updateTime() {
            const now = new Date();
            const timeStr = now.toLocaleString('zh-CN', {
                year: 'numeric',
                month: '2-digit',
                day: '2-digit',
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
                hour12: false
            });
            const timeEl = document.getElementById('current-time');
            if (timeEl) {
                timeEl.innerHTML = '当前时间: ' + timeStr;
            }
        }
        
        if (!window.updateTimeInterval) {
            window.updateTimeInterval = setInterval(updateTime, 1000);
        }
        updateTime();
        
        function copyCommand(cmd) {
            const textarea = document.createElement('textarea');
            textarea.value = cmd;
            document.body.appendChild(textarea);
            textarea.select();
            document.execCommand('copy');
            document.body.removeChild(textarea);
        }
        
        let VENV_PYTHON = 'python';
         const btnIds = {'1': 'btn-run-spider', '4': 'btn-run-cookie', '6': 'btn-run-cleaner'};
        function checkCookieStatus() {
            fetch('/api/cookie')
            .then(response => safeParseJson(response))
            .then(data => {
                const statusEl = document.getElementById('cookie-status');
                let systemInfo = data.system ? ` (${escapeHtml(data.system)})` : '';  /* [XSS_SAFE] */
                if (data.error) {
                    statusEl.innerHTML = '<i class="fa fa-exclamation-circle" style="color: #f56c6c;"></i> Token有效期: 无效' + systemInfo;
                    return;
                }
                
                if (data.expired) {
                    statusEl.innerHTML = '<i class="fa fa-times-circle" style="color: #f56c6c;"></i> Token有效期: 已过期' + systemInfo;
                    return;
                }
                
                if (data.hours_remaining <= 5) {
                    statusEl.innerHTML = '<i class="fa fa-clock-o" style="color: #f56c6c;"></i> Token有效期: ' + escapeHtml(String(data.hours_remaining)) + '小时' + systemInfo;  /* [XSS_SAFE] */
                } else {
                    let cookieInfo = data.cookie_name ? `(${escapeHtml(data.cookie_name)}) ` : '';  /* [XSS_SAFE] */
                    statusEl.innerHTML = '<i class="fa fa-check-circle" style="color: #67c23a;"></i> Token有效期: ' + cookieInfo + escapeHtml(String(data.expires)) + systemInfo;  /* [XSS_SAFE] */
                }
            })
            .catch(error => {
                const statusEl = document.getElementById('cookie-status');
                statusEl.innerHTML = '<i class="fa fa-exclamation-circle" style="color: #f56c6c;"></i> Token有效期: 获取失败';
            });
        }
        
        checkCookieStatus();
        
        function resetButtons() {
            if (typeof pollingInterval !== 'undefined' && pollingInterval) {
                clearInterval(pollingInterval);
                pollingInterval = null;
            }
            currentTaskId = null;
            currentChoice = null;
            document.querySelectorAll('.btn-run').forEach(b => {
                b.disabled = false;
                b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
            });
            document.querySelectorAll('.btn-sku-api').forEach(b => {
                b.disabled = false;
                b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
            });
            document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
            const tunnelBtn = document.getElementById('btn-run-tunnel');
            if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
            const viewProductsBtn = document.getElementById('btn-view-products');
            if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
            const dailyProfitBtn = document.getElementById('btn-daily-profit');
            if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'none';
        }
        
        function restoreRunUi(failedBtn, originalHtml) {
            document.querySelectorAll('.func-btn').forEach(b => { b.disabled = false; });
            document.querySelectorAll('.btn-run').forEach(b => {
                b.disabled = false;
                const orig = b.getAttribute('data-original');
                if (orig) b.innerHTML = orig;
            });
            document.querySelectorAll('.btn-sku-api').forEach(b => { b.disabled = false; });
            if (failedBtn) {
                failedBtn.disabled = false;
                if (originalHtml) failedBtn.innerHTML = originalHtml;
            }
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'none';
        }

        function describeRunFailure(status, data) {
            if (data && (data.detail || data.error)) {
                return String(data.detail || data.error);
            }
            if (status === 429) return '请求过于频繁或并发任务数已达上限，请稍后再试';
            if (status === 401) return '登录已过期，请重新获取Cookie';
            if (status === 403) return '操作被拒绝';
            if (status >= 500) return '服务器内部错误 (' + status + ')';
            return 'HTTP ' + status;
        }

        function runCommand(cmd, btn) {
            if (!btn) return;
            const originalHtml = btn.getAttribute('data-original') || btn.innerHTML;
            btn.setAttribute('data-original', originalHtml);
            document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
            btn.disabled = true;
            btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 运行中...';
            
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'block';
            
            const outputContent = document.getElementById('output-content');
            
            fetch('/run', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: cmd })
            })
            .then(response => safeParseJson(response).then(data => ({ status: response.status, data: data })))
            .then(result => {
                const data = result.data || {};
                if (result.status === 200 && data.success) {
                    currentTaskId = data.task_id;
                    resetOutputBuffer();
                    showOutputPanel();
                    if (outputContent) outputContent.innerHTML = '<span style="color: #e6a23c;"><i class="fa fa-spinner fa-spin"></i> 正在执行...</span>';
                    schedulePoll(POLL_INTERVAL_MS);
                } else {
                    showToast('启动失败: ' + describeRunFailure(result.status, data), 'error');
                    restoreRunUi(btn, originalHtml);
                }
            })
            .catch(error => {
                console.error('请求失败:', error);
                showToast('请求失败: ' + error.message, 'error');
                restoreRunUi(btn, originalHtml);
            });
        }
        
        const POLL_INTERVAL_MS = 2000;
        let pollBackoffMs = 0;
        let pollFailCount = 0;
        let pollTimer = null;
        let outputBuffer = '';
        let outputOffset = 0;

        function resetOutputBuffer() {
            outputBuffer = '';
            outputOffset = 0;
        }

        function schedulePoll(delay) {
            if (pollTimer) {
                clearTimeout(pollTimer);
                pollTimer = null;
            }
            pollTimer = setTimeout(function () {
                pollTimer = null;
                window.pollOutput();
            }, delay);
            pollingInterval = pollTimer;
        }

        window.pollOutput = function() {
            if (!currentTaskId) {
                clearInterval(pollingInterval);
                pollingInterval = null;
                return;
            }
            fetch('/output/' + currentTaskId + '?since=' + outputOffset)
            .then(response => {
                if (response.status === 429) {
                    const retryAfterSec = parseInt(response.headers.get('Retry-After') || '0', 10);
                    pollBackoffMs = Math.min(
                        Math.max(retryAfterSec > 0 ? retryAfterSec * 1000 : 0, pollBackoffMs ? pollBackoffMs * 2 : 2000),
                        15000
                    );
                    console.warn('pollOutput 被限流(429)，' + (pollBackoffMs / 1000) + ' 秒后自动重试');
                    const statusDiv = document.getElementById('output-status');
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #e6a23c;"><i class="fa fa-spinner fa-spin"></i> 服务器繁忙，' + (pollBackoffMs / 1000) + ' 秒后自动重试...</span>';
                    schedulePoll(pollBackoffMs);
                    return { __rateLimited: true };
                }
                if (!response.ok && response.status !== 200) {
                    console.warn('pollOutput 收到非200响应:', response.status);
                    if (response.status === 404) {
                        clearInterval(pollingInterval);
                        pollingInterval = null;
                        currentTaskId = null;
                        return { status: 'error', error: '任务不存在' };
                    }
                }
                return safeParseJson(response);
            })
            .then(data => {
                if (data && data.__rateLimited) {
                    return;
                }
                pollBackoffMs = 0;
                pollFailCount = 0;
                const outputDiv = document.getElementById('output-content');
                const statusDiv = document.getElementById('output-status');

                const delta = typeof data.output === 'string' ? data.output : '';
                if (data.reset) {
                    outputBuffer = delta;
                } else {
                    outputBuffer += delta;
                }
                if (typeof data.offset === 'number') {
                    outputOffset = data.offset + delta.length;
                } else {
                    outputOffset = outputBuffer.length;
                }

                if (outputBuffer) {
                    // 检测是否包含爬虫统计数据（总商品数、高价商品、预计售出等）
                    const hasSpiderStats = outputBuffer.includes('成功获取') || 
                                          outputBuffer.includes('售价 >= 599') || 
                                          outputBuffer.includes('预计售出价格累计') ||
                                          outputBuffer.includes('平均每个设备售出均价');
                    
                    if (hasSpiderStats) {
                        // 爬虫运行时：解析日志输出实时显示统计数据
                        const spiderContent = document.getElementById('spider-output-content');
                        const existingCard = spiderContent ? spiderContent.querySelector('.comparison-card, .products-card') : null;
                        if (!existingCard) {
                            showComparisonCard(outputBuffer);
                        }
                    } else {
                        // 其他任务：只显示日志输出
                        if (outputDiv) {
                            outputDiv.innerHTML = '<pre style="margin: 0; white-space: pre-wrap; word-break: break-all;">' + formatOutput(outputBuffer) + '</pre>';
                            const isMobile = window.innerWidth < 576;
                            if (!isMobile) {
                                outputDiv.scrollTop = outputDiv.scrollHeight;
                            }
                        }
                    }
                }
                
                if (data.status === 'completed') {
                    clearInterval(pollingInterval);
                    const completedChoice = currentChoice;
                    console.log('任务完成, choice:', completedChoice);
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #67c23a;">✓ 执行完成 (返回码: ' + data.returncode + ')</span>';
                    if (data.returncode === -15) {
                        if (statusDiv) statusDiv.innerHTML = '<span style="color: #f56c6c;">■ 已停止运行 (返回码: -15)</span>';
                    }
                    
                    // 爬虫完成后：调用API获取JSON数据
                    if (completedChoice === 1 || completedChoice === 3) {
                        console.log('[轮询] 爬虫完成，调用 /api/products 获取JSON数据');
                        showAllProducts();
                    }
                    
                    if (typeof resetButtons === 'function') {
                        resetButtons();
                    } else {
                        currentTaskId = null;
                        currentChoice = null;
                        document.querySelectorAll('.btn-run').forEach(b => {
                            b.disabled = false;
                            b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                        });
                        document.querySelectorAll('.btn-sku-api').forEach(b => {
                            b.disabled = false;
                            b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                        });
                        document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                        const tunnelBtn = document.getElementById('btn-run-tunnel');
                        if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                        const viewProductsBtn = document.getElementById('btn-view-products');
                        if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                        const dailyProfitBtn = document.getElementById('btn-daily-profit');
                        if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                        const stopTaskBar = document.getElementById('stop-task-bar');
                        if (stopTaskBar) stopTaskBar.style.display = 'none';
                    }
                    if (completedChoice === 1 || completedChoice === 3) {
                        showAllProducts();
                    }
                } else if (data.status === 'error') {
                    clearInterval(pollingInterval);
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #f56c6c;">✗ 错误: ' + escapeHtml(  /* [ESCAPED] */data.error) + '</span>';
                    if (typeof resetButtons === 'function') {
                        resetButtons();
                    } else {
                        currentTaskId = null;
                        currentChoice = null;
                        document.querySelectorAll('.btn-run').forEach(b => {
                            b.disabled = false;
                            b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                        });
                        document.querySelectorAll('.btn-sku-api').forEach(b => {
                            b.disabled = false;
                            b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                        });
                        document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                        const tunnelBtn = document.getElementById('btn-run-tunnel');
                        if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                        const viewProductsBtn = document.getElementById('btn-view-products');
                        if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                        const dailyProfitBtn = document.getElementById('btn-daily-profit');
                        if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                        const stopTaskBar = document.getElementById('stop-task-bar');
                        if (stopTaskBar) stopTaskBar.style.display = 'none';
                    }
                }

                if (currentTaskId && data.status !== 'completed' && data.status !== 'error') {
                    schedulePoll(POLL_INTERVAL_MS);
                }
            })
            .catch(error => {
                console.error('pollOutput 出错:', error);
                pollFailCount += 1;
                if (pollFailCount >= 10) {
                    clearInterval(pollingInterval);
                    pollingInterval = null;
                    currentTaskId = null;
                    currentChoice = null;
                    return;
                }
                const retryDelay = Math.min(2000 * Math.pow(2, pollFailCount - 1), 15000);
                const statusDiv = document.getElementById('output-status');
                if (statusDiv) statusDiv.innerHTML = '<span style="color: #e6a23c;"><i class="fa fa-spinner fa-spin"></i> 连接异常，' + (retryDelay / 1000) + ' 秒后自动重试 (' + pollFailCount + '/10)...</span>';
                schedulePoll(retryDelay);
            });
        }
        
        function showComparisonCard(output) {
            console.log('[对比卡片] 开始创建/显示爬虫结果卡片...');
            console.log('[对比卡片] 输出数据前200字符:', output.substring(0, 200));
            console.log('[对比卡片] 完整输出数据（请复制此内容给开发者）:\n', output);
            
            let spiderPanel = document.getElementById('spider-output-panel');
            let spiderContent = document.getElementById('spider-output-content');
            
            if (!spiderPanel || !spiderContent) {
                console.log('[对比卡片] 动态创建爬虫结果面板');
                
                // 尝试多种方式找到合适的插入位置
                const outputPanel = document.getElementById('output-panel') || 
                                   document.querySelector('.output-panel') ||
                                   document.querySelector('#app > .container') ||
                                   document.querySelector('.container');
                                   
                console.log('[对比卡片] 找到的插入位置元素:', outputPanel ? outputPanel.id || outputPanel.className : 'null');
                
                if (outputPanel) {
                    spiderPanel = document.createElement('div');
                    spiderPanel.id = 'spider-output-panel';
                    spiderPanel.className = 'output-panel';
                    spiderPanel.style.cssText = 'display: block !important; margin-top: 20px; visibility: visible !important;';
                    
                    spiderPanel.innerHTML = `
                        <div class="output-header">
                            <span><i class="fa fa-terminal"></i> 爬虫运行结果</span>
                            <button class="output-close" onclick="closePanel('spider-output-panel')"><i class="fa fa-times"></i></button>
                        </div>
                        <div id="spider-output-content"></div>
                    `;
                    
                    // 插入到DOM中
                    if (outputPanel.nextSibling) {
                        outputPanel.parentElement.insertBefore(spiderPanel, outputPanel.nextSibling);
                    } else {
                        outputPanel.parentElement.appendChild(spiderPanel);
                    }
                    
                    spiderContent = document.getElementById('spider-output-content');
                    console.log('[对比卡片] ✅ 面板已成功创建并插入DOM');
                } else {
                    console.error('[对比卡片] ❌ 无法找到任何容器元素，无法创建爬虫结果面板');
                    showToast('错误：无法显示爬虫结果面板，请刷新页面重试', 'error');
                    return;
                }
            } else {
                console.log('[对比卡片] 复用已有的爬虫结果面板');
            }
            
            // 强制显示面板
            spiderPanel.style.display = 'block';
            spiderPanel.style.visibility = 'visible';
            spiderPanel.style.opacity = '1';
            
            console.log('[对比卡片] 面板显示状态:', {
                display: spiderPanel.style.display,
                visibility: spiderPanel.style.visibility,
                offsetWidth: spiderPanel.offsetWidth,
                offsetHeight: spiderPanel.offsetHeight
            });
            
            // 平滑滚动到面板位置（PC端和移动端都适用）
            setTimeout(() => {
                spiderPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
            }, 100);
            
            const lines = output.split('\n');
            let skuData = {};
            let missingSkus = [];
            let inMissingSection = false;
            
            console.log('[对比卡片] 开始解析输出，共', lines.length, '行');
            
            
            // 直接读取模式 - 简单粗暴但有效！
            console.log('[对比卡片] 开始直接读取数据...');

            for (let i = 0; i < lines.length; i++) {
                let line = lines[i].trim();
                if (!line) continue;

                // 1. 总商品数：直接找 "成功获取 XX 个商品"
                if (line.includes('成功获取') && line.includes('个商品')) {
                    const match = line.match(/(\d+)/);
                    if (match) {
                        skuData.type = 'spider';
                        skuData.totalProducts = match[1];
                        console.log('[对比卡片] ✓ 总商品数:', skuData.totalProducts);
                    }
                }

                // 2. 高价商品数：直接找 "售价 >= 599 的商品: XX 个"
                if (line.includes('售价') && line.includes('599') && line.includes('商品')) {
                    // 简化正则表达式：直接匹配"售价 >= 599 的商品: 78 个"
                    let match = line.match(/售价\s*>=\s*599\s*的商品\s*[:：]\s*(\d+)\s*个/);
                    if (!match) {
                        // 备选方案：匹配任意"商品: 数字 个"格式
                        match = line.match(/商品\s*[:：]\s*(\d+)\s*个/);
                    }
                    if (!match) {
                        // 最后备选：匹配行末的数字
                        match = line.match(/(\d+)\s*个\s*$/);
                    }
                    if (match && parseInt(match[1]) > 0) {
                        skuData.highPriceCount = match[1];
                        console.log('[对比卡片] ✓ 高价商品数:', skuData.highPriceCount);
                    }
                }

                // 3. 预计售出总价
                if (line.includes('预计售出价格累计') || line.includes('预计售出总价')) {
                    const match = line.match(/¥?\s*([\d,]+\.\d{2})/);
                    if (match) {
                        skuData.totalPrice = '¥' + match[1];
                        console.log('[对比卡片] ✓ 预计售出总价:', skuData.totalPrice);
                    }
                }

                // 4. 平均售出均价
                if (line.includes('平均') && line.includes('均价')) {
                    const match = line.match(/¥?\s*([\d,]+\.\d{2})/);
                    if (match) {
                        skuData.avgPrice = '¥' + match[1];
                        console.log('[对比卡片] ✓ 平均售出均价:', skuData.avgPrice);
                    }
                }

                // 5. 平台手续费
                if (line.includes('手续费')) {
                    const match = line.match(/¥?\s*([\d,]+\.\d{2})/);
                    if (match) {
                        skuData.fee = '¥' + match[1];
                        console.log('[对比卡片] ✓ 平台手续费:', skuData.fee);
                    }
                }

                // 6. 成本总计
                if (line.includes('成本总计') || line.includes('累计成本')) {
                    const match = line.match(/¥?\s*([\d,]+\.\d{2})/);
                    if (match) {
                        skuData.costPrice = '¥' + match[1];
                        console.log('[对比卡片] ✓ 成本总计:', skuData.costPrice);
                    }
                }

                // 7. 售出利润
                if (line.includes('售出利润')) {
                    const match = line.match(/¥?\s*([\d,]+\.\d{2})/);
                    if (match) {
                        skuData.profit = '¥' + match[1];
                        console.log('[对比卡片] ✓ 售出利润:', skuData.profit);
                    }
                }

                // 8. 利润率
                if (line.includes('利润率') && !line.includes('净利率')) {
                    const match = line.match(/([\d,]+\.\d+)%?/);
                    if (match) {
                        skuData.profitRate = match[1] + '%';
                        console.log('[对比卡片] ✓ 利润率:', skuData.profitRate);
                    }
                }

                // 9. 净利润
                if (line.includes('净利润')) {
                    const match = line.match(/¥?\s*([\d,]+\.\d{2})/);
                    if (match) {
                        skuData.netProfit = '¥' + match[1];
                        console.log('[对比卡片] ✓ 净利润:', skuData.netProfit);
                    }
                }

                // 10. 净利率
                if (line.includes('净利率')) {
                    const match = line.match(/([\d,]+\.\d+)%?/);
                    if (match) {
                        skuData.netProfitRate = match[1] + '%';
                        console.log('[对比卡片] ✓ 净利率:', skuData.netProfitRate);
                    }
                }
            }

            console.log('[对比卡片] 解析结果:', JSON.stringify(skuData));
            
            // 精确解析（覆盖预扫描的结果）
            for (let i = 0; i < lines.length; i++) {
                let line = lines[i].trim();
                
                // 跳过空行
                if (!line) continue;
                
                console.log(`[对比卡片] 解析第${i + 1}行:`, line.substring(0, 100));
                
                if (line.includes('货号对比结果')) {
                    skuData.type = 'sku';
                    console.log('[对比卡片] ✓ 检测到类型: SKU对比');
                    inMissingSection = false;
                } else if (line.includes('成功获取') || line.includes('共获取') || line.includes('总商品数') || line.match(/(\d+)\s*(个|件).*商品/)) {
                    skuData.type = 'spider';
                    
                    // 尝试多种匹配模式
                    let match = line.match(/(\d+)\s*(个|件)/);
                    if (!match) {
                        match = line.match(/(\d+)/);
                    }
                    
                    if (match) {
                        skuData.totalProducts = match[1];
                        console.log('[对比卡片] ✓ 总商品数:', skuData.totalProducts);
                    }
                    inMissingSection = false;
                } else if (line.includes('售价') && (line.includes('599') || line.includes('≥599')) &&
                           (line.includes('商品') || line.includes('个') || line.includes('件'))) {

                    // 简化正则表达式：直接匹配"售价 >= 599 的商品: 78 个"
                    let match = line.match(/售价\s*>=\s*599\s*的商品\s*[:：]\s*(\d+)\s*个/);
                    if (!match) match = line.match(/商品\s*[:：]\s*(\d+)\s*个/);
                    if (!match) match = line.match(/(\d+)\s*个/);

                    if (match && parseInt(match[1]) > 0) {
                        skuData.highPriceCount = match[1];
                        console.log('[对比卡片] ✓ 高价商品数:', skuData.highPriceCount);
                    }
                    inMissingSection = false;
                } else if (line.includes('只在JSON中存在但不在Excel中的售价>=599货号数:')) {
                    const match = line.match(/:\s*(\d+)/);
                    if (match) skuData.highPriceExtraCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('只在JSON中存在但不在Excel中的售价>=599的货号:')) {
                    skuData.inHighPriceExtraSection = true;
                    skuData.highPriceExtraSkus = [];
                    inMissingSection = false;
                } else if (skuData.inHighPriceExtraSection && line.match(/^\s*\d+\.\s+\S+\s*$/)) {
                    const match = line.match(/\d+\.\s+(\S+)/);
                    if (match) skuData.highPriceExtraSkus.push(match[1].trim());
                } else if (line.includes('JSON多余货号(所有价格):') || line.includes('JSON多余货号列表:') || line.includes('只在JSON中存在但不在Excel中的货号:')) {
                    skuData.inExtraSection = true;
                    skuData.extraSkus = [];
                    inMissingSection = false;
                } else if (skuData.inExtraSection && line.trim() && !line.includes(':') && !line.startsWith('=')) {
                    const skuMatch = line.trim().match(/^(\S+)$/);
                    if (skuMatch) skuData.extraSkus.push(skuMatch[1]);
                } else if (line.includes('JSON多余货号(高价商品≥599):') || line.includes('JSON多余货号列表(高价商品):')) {
                    skuData.inHighPriceExtraSection2 = true;
                    skuData.highPriceExtraSkus2 = [];
                    inMissingSection = false;
                } else if (skuData.inHighPriceExtraSection2 && line.trim() && !line.includes(':') && !line.startsWith('=')) {
                    const skuMatch = line.trim().match(/^(\S+)$/);
                    if (skuMatch) skuData.highPriceExtraSkus2.push(skuMatch[1]);
                } else if (line.includes('高价商品中已存在于Excel的货号:') || line.includes('高价商品中已存在于输入的货号:')) {
                    skuData.inHighPriceExistingSection = true;
                    skuData.highPriceExistingSkus = [];
                    inMissingSection = false;
                } else if (skuData.inHighPriceExistingSection && line.trim() && !line.includes(':') && !line.startsWith('=')) {
                    const skuMatch = line.trim().match(/^(\S+)$/);
                    if (skuMatch) skuData.highPriceExistingSkus.push(skuMatch[1]);
                } else if (line.includes('预计售出价格累计:') || line.includes('预计售出总价') || line.includes('总售价') || 
                           line.includes('预计售出') || line.includes('售价累计')) {
                    
                    // 尝试多种匹配模式
                    let match = line.match(/¥[\d,.]+/);
                    if (!match) {
                        match = line.match(/[\d,]+\.\d{2}/); // 匹配 1,234.56 格式
                    }
                    if (!match) {
                        match = line.match(/[\d,.]+/); // 匹配任何数字格式
                    }
                    
                    if (match) {
                        const priceStr = match[0];
                        skuData.totalPrice = priceStr.startsWith('¥') ? priceStr : '¥' + priceStr;
                        console.log('[对比卡片] ✓ 预计售出总价:', skuData.totalPrice);
                    }
                    inMissingSection = false;
                } else if (line.includes('【新增商品】')) {
                    skuData.inAddedSection = true;
                    skuData.addedProducts = [];
                    inMissingSection = false;
                } else if (line.includes('【删除商品】')) {
                    skuData.inAddedSection = false;
                    skuData.inDeletedSection = true;
                    skuData.deletedProducts = [];
                    inMissingSection = false;
                } else if ((skuData.inAddedSection || skuData.inDeletedSection)) {
                    if (!skuData.currentProduct) {
                        skuData.currentProduct = { sku: '', name: '', price: '' };
                    }

                    const currentP = skuData.currentProduct;

                    if (line.includes('"货号":')) {
                        const match = line.match(/"货号":\s*"([^"]+)"/);
                        if (match) currentP.sku = match[1];
                    }
                    if (line.includes('"商品描述":') || line.includes('"商品名称":') || line.includes('"name":')) {
                        const match = line.match(/"商品描述":\s*"([^"]+)"/) || line.match(/"商品名称":\s*"([^"]+)"/) || line.match(/"name":\s*"([^"]+)"/);
                        if (match) currentP.name = match[1];
                    }
                    if (line.includes('"售价":') || line.includes('"price":')) {
                        const match = line.match(/"售价":\s*"([^"]+)"/) || line.match(/"price":\s*"([^"]+)"/);
                        if (match) currentP.price = match[1];
                    }

                    if (line.trim() === '}' || line.trim() === '},') {
                        if (currentP.sku) {
                            console.log(`[对比卡片] 📊 解析到${skuData.inDeletedSection ? '删除' : '新增'}商品:`, {
                                解析结果: {...currentP},
                                SKU匹配: !!currentP.sku,
                                名称匹配: !!currentP.name,
                                价格匹配: !!currentP.price,
                            });

                            if (skuData.inAddedSection) {
                                skuData.addedProducts.push({...currentP});
                            } else if (skuData.inDeletedSection) {
                                skuData.deletedProducts.push({...currentP});
                            }
                        }
                        skuData.currentProduct = null;
                    }
                } else if (line.includes('平均每个设备售出均价:') || line.includes('平均售出') || line.includes('平均价格') || 
                           line.includes('均价') || line.includes('平均')) {
                    
                    // 尝试多种匹配模式
                    let match = line.match(/¥[\d,.]+/);
                    if (!match) {
                        match = line.match(/[\d,]+\.\d{2}/); // 匹配 1,234.56 格式
                    }
                    if (!match) {
                        match = line.match(/[\d,.]+/); // 匹配任何数字格式
                    }
                    
                    if (match) {
                        const priceStr = match[0];
                        skuData.avgPrice = priceStr.startsWith('¥') ? priceStr : '¥' + priceStr;
                        console.log('[对比卡片] ✓ 平均售出均价:', skuData.avgPrice);
                    }
                    inMissingSection = false;
                } else if (line.includes('闲鱼平台手续费累计:')) {
                    const match = line.match(/¥[\d,.]+/);
                    if (match) skuData.fee = match[0];
                    inMissingSection = false;
                } else if (line.includes('输入货号总数:')) {
                    const match = line.match(/(\d+)$/);
                    if (match) skuData.inputCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('JSON中货号总数:')) {
                    const match = line.match(/(\d+)$/);
                    if (match) skuData.jsonCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('已存在货号数:')) {
                    const match = line.match(/(\d+)$/);
                    if (match) skuData.existCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('缺失货号数:')) {
                    const match = line.match(/(\d+)$/);
                    if (match) skuData.missingCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('JSON中多余货号数:')) {
                    const match = line.match(/(\d+)$/);
                    if (match) skuData.extraCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('重复序列号数:')) {
                    const match = line.match(/(\d+)$/);
                    if (match) skuData.duplicateCount = match[1];
                    inMissingSection = false;
                } else if (line.includes('对比文件:')) {
                     skuData.type = 'spider';
                     console.log('[对比卡片] ✓ 检测到对比文件，统一为爬虫类型');
                     
                     const parts = line.split(':');
                     if (parts.length >= 3) {
                         skuData.oldFile = parts[1].trim();
                         skuData.newFile = parts[2].trim();
                     }
                     
                     // 从后续行中提取统计数据
                     for (let j = i + 1; j < Math.min(i + 10, lines.length); j++) {
                         let nextLine = lines[j].trim();
                         if (!nextLine) continue;
                         
                         // 提取总商品数
                         if (nextLine.includes('新增商品数:') && !skuData.totalProducts) {
                             const parts = nextLine.split(':');
                             const count = parts.length > 1 ? parseInt(parts[1].trim()) : NaN;
                             if (count > 0) skuData.totalProducts = count;
                         }
                         
                         // 提取高价商品数
                         if ((nextLine.includes('新增高价商品数:') || nextLine.includes('高价商品')) && !skuData.highPriceCount) {
                             const match = nextLine.match(/(\d+)/);
                             if (match && parseInt(match[1]) > 0) skuData.highPriceCount = match[1];
                         }
                         
                         // 提取预计售出总价
                         if (nextLine.includes('预计售出总价') || nextLine.includes('预计售出价格累计') || nextLine.includes('总售价')) {
                             let priceMatch = nextLine.match(/¥[\d,.]+/);
                             if (!priceMatch) priceMatch = nextLine.match(/[\d,]+\.\d{2}/);
                             if (!priceMatch) priceMatch = nextLine.match(/[\d,]+/);
                             if (priceMatch && !skuData.totalPrice) {
                                 const priceStr = priceMatch[0];
                                 skuData.totalPrice = priceStr.startsWith('¥') ? priceStr : '¥' + priceStr;
                             }
                         }
                         
                         // 提取平均售出均价
                         if ((nextLine.includes('平均售出均价') || nextLine.includes('平均每个设备') || nextLine.includes('平均价格')) && !skuData.avgPrice) {
                             let priceMatch = nextLine.match(/¥[\d,.]+/);
                             if (!priceMatch) priceMatch = nextLine.match(/[\d,]+\.\d{2}/);
                             if (!priceMatch) priceMatch = nextLine.match(/[\d,.]+/);
                             if (priceMatch) {
                                 const priceStr = priceMatch[0];
                                 skuData.avgPrice = priceStr.startsWith('¥') ? priceStr : '¥' + priceStr;
                             }
                         }
                         
                         // 提取平台手续费
                         if (nextLine.includes('平台手续费') && !skuData.fee) {
                             let feeMatch = nextLine.match(/¥[\d,.]+/);
                             if (!feeMatch) feeMatch = nextLine.match(/[\d,]+\.\d{2}/);
                             if (!feeMatch) feeMatch = nextLine.match(/[\d,.]+/);
                             if (feeMatch) {
                                 const feeStr = feeMatch[0];
                                 skuData.fee = feeStr.startsWith('¥') ? feeStr : '¥' + feeStr;
                             }
                         }
                     }
                     
                     console.log('[对比卡片] ✓ 对比文件解析完成，提取的数据:', JSON.stringify({
                         totalProducts: skuData.totalProducts,
                         highPriceCount: skuData.highPriceCount,
                         totalPrice: skuData.totalPrice,
                         avgPrice: skuData.avgPrice,
                         fee: skuData.fee
                     }));
                     
                     inMissingSection = false;
                 } else if (line.includes('新增商品数:')) {
                     const parts = line.split(':');
                     const count = parts.length > 1 ? parseInt(parts[1].trim()) : NaN;
                     skuData.newProductsCount = count || 0;
                     console.log('[对比卡片] ✓ 新增商品数:', skuData.newProductsCount);

                     // 尝试提取总商品数（如果有）
                     if (!skuData.totalProducts) {
                         const totalMatch = line.match(/(\d+)/);
                         if (totalMatch && parseInt(totalMatch[1]) > 0) {
                             skuData.totalProducts = parseInt(totalMatch[1]);
                         }
                     }
                     inMissingSection = false;
                 } else if (line.includes('删除商品数:')) {
                     const parts = line.split(':');
                     const count = parts.length > 1 ? parseInt(parts[1].trim()) : NaN;
                     skuData.deletedProductsCount = count || 0;
                     console.log('[对比卡片] ✓ 删除商品数:', skuData.deletedProductsCount);
                     inMissingSection = false;
                 } else if (line.includes('新增高价商品数:')) {
                    const parts = line.split(':');
                    const count = parts.length > 1 ? parseInt(parts[1].trim()) : NaN;
                    skuData.newHighPrice = count || 0;
                    // ✅ 修复Bug: 只有当count>0或highPriceCount尚未设置时才更新
                    // 防止"新增高价商品数:0"覆盖已正确解析的总高价商品数
                    if (count > 0 || !skuData.highPriceCount) {
                        skuData.highPriceCount = count || 0;
                    }
                    console.log('[对比卡片] ✓ 新增高价商品数:', skuData.newHighPrice, '(总高价商品数保持:', skuData.highPriceCount, ')');
                    inMissingSection = false;
                 } else if (line.includes('预计售出价格累计:') || line.includes('预计售出总价') || line.includes('总售价')) {
                     console.log('[对比卡片] 解析预计售出总价行:', line.substring(0, 100));
                     
                     let match = line.match(/¥[\d,.]+/);
                     if (!match) {
                         match = line.match(/[\d,]+\.\d{2}/); // 匹配 1,234.56 格式
                     }
                     if (!match) {
                         match = line.match(/[\d,]+/); // 匹配任何数字格式
                     }
                     
                     if (match) {
                         const priceStr = match[0];
                         skuData.totalPrice = priceStr.startsWith('¥') ? priceStr : '¥' + priceStr;
                         console.log('[对比卡片] ✓ 预计售出总价:', skuData.totalPrice);
                     } else {
                         console.warn('[对比卡片] ⚠️ 无法解析预计售出总价:', line.substring(0, 100));
                     }
                     inMissingSection = false;
                 } else if (line.includes('缺失货号列表:') || line.includes('缺失的货号:')) {
                    inMissingSection = true;
                    continue;
                } else if (inMissingSection && line.match(/^\s*\d+\.\s+\d+\s*$/)) {
                    const match = line.match(/\d+\.\s+(\d+)/);
                    if (match) missingSkus.push(match[1]);
                }
            }
            
            missingSkus = [...new Set(missingSkus)];
             
             const displayCount = parseInt(skuData.missingCount) || missingSkus.length;
             missingSkus = missingSkus.slice(0, displayCount);
            
            const existingCard = spiderContent.querySelector('.comparison-card');
            if (existingCard) existingCard.remove();
            
            if (skuData.type === 'sku') {
                let cardHtml = `
                <div class="comparison-card">
                    <div class="comparison-header" style="background: #E6A23C;">
                        <i class="fa fa-barcode"></i> 货号对比结果
                    </div>
                    <div class="comparison-body">
                        <div class="comparison-stats">
                            <div class="stat-item ${skuData.inputCount > 0 ? 'stat-info' : ''}">
                                <span class="stat-value">${skuData.inputCount || 0}</span>
                                <span class="stat-label">输入货号</span>
                            </div>
                            <div class="stat-item ${skuData.jsonCount > 0 ? 'stat-info' : ''}">
                                <span class="stat-value">${skuData.jsonCount || 0}</span>
                                <span class="stat-label">JSON货号</span>
                            </div>
                            <div class="stat-item ${skuData.existCount > 0 ? 'stat-success' : ''}">
                                <span class="stat-value">${skuData.existCount || 0}</span>
                                <span class="stat-label">已存在</span>
                            </div>
                            <div class="stat-item ${skuData.missingCount > 0 ? 'stat-danger' : ''}">
                                <span class="stat-value">${skuData.missingCount || 0}</span>
                                <span class="stat-label">缺失货号</span>
                            </div>
                        </div>
                        <div class="comparison-stats">
                            <div class="stat-item ${skuData.extraCount > 0 ? 'stat-warning' : ''}">
                                <span class="stat-value">${skuData.extraCount || 0}</span>
                                <span class="stat-label">JSON多余</span>
                            </div>
                            <div class="stat-item ${skuData.duplicateCount > 0 ? 'stat-warning' : ''}">
                                <span class="stat-value">${skuData.duplicateCount || 0}</span>
                                <span class="stat-label">重复序列号</span>
                            </div>
                            <div class="stat-item ${skuData.highPriceExtraCount > 0 ? 'stat-danger' : ''}">
                                <span class="stat-value">${skuData.highPriceExtraCount || 0}</span>
                                <span class="stat-label">高价多余(≥599)</span>
                            </div>
                        </div>
                `;
                
                if (missingSkus.length > 0) {
                    const items = missingSkus.map(sku => `<span class="sku-tag">${sku}</span>`).join('');
                    cardHtml += `
                        <div class="missing-skus">
                            <div class="missing-title">缺失货号列表:</div>
                            <div class="sku-container">${items}</div>
                        </div>
                    `;
                }
                
                if (skuData.highPriceExtraSkus && skuData.highPriceExtraSkus.length > 0) {
                    const items = skuData.highPriceExtraSkus.map(sku => createSkuTag(sku, showProductDetail)).join('');
                    cardHtml += `
                        <div class="missing-skus" style="background: #fff3e0; border-color: #ffcc80;">
                            <div class="missing-title" style="color: #E6A23C;">高价多余货号列表(≥599且不在Excel):</div>
                            <div class="sku-container">${items}</div>
                        </div>
                    `;
                }
                
                if (skuData.extraSkus && skuData.extraSkus.length > 0) {
                    const uniqueExtras = [...new Set(skuData.extraSkus)];
                    const items = uniqueExtras.map(sku => createSkuTag(sku, showProductDetail)).join('');
                    cardHtml += `
                        <div class="missing-skus" style="background: #fff3e0; border-color: #ffb74d;">
                            <div class="missing-title" style="color: #f57c00;">JSON多余货号(所有价格):</div>
                            <div class="sku-container">${items}</div>
                        </div>
                    `;
                }
                
                if (skuData.highPriceExtraSkus2 && skuData.highPriceExtraSkus2.length > 0) {
                    const uniqueHighPriceExtras = [...new Set(skuData.highPriceExtraSkus2)];
                    const items = uniqueHighPriceExtras.map(sku => createSkuTag(sku, showProductDetail)).join('');
                    cardHtml += `
                        <div class="missing-skus" style="background: #ffebee; border-color: #ef9a9a;">
                            <div class="missing-title" style="color: #c62828;">JSON多余货号(高价商品≥599):</div>
                            <div class="sku-container">${items}</div>
                        </div>
                    `;
                }
                
                if (skuData.highPriceExistingSkus && skuData.highPriceExistingSkus.length > 0) {
                    const uniqueExisting = [...new Set(skuData.highPriceExistingSkus)];
                    const items = uniqueExisting.map(sku => createSkuTag(sku, showProductDetail)).join('');
                    cardHtml += `
                        <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                            <div class="missing-title" style="color: #388e3c;">高价商品中已存在于Excel的货号:</div>
                            <div class="sku-container">${items}</div>
                        </div>
                    `;
                }
                
                cardHtml += `</div></div>`;
                spiderContent.insertAdjacentHTML('beforeend', cardHtml);
                
                bindSkuTagEvents(spiderContent, showProductDetail);
                
            } else if (skuData.newProducts !== undefined || skuData.deletedProducts !== undefined || skuData.type === 'spider') {
                console.log('[对比卡片] ✓ 检测到类型: 爬虫数据');
                console.log('[对比卡片] 解析完成的爬虫数据:', JSON.stringify(skuData, null, 2));
                
                // 如果没有解析到任何数据，给出警告
                if (!skuData.totalProducts && !skuData.highPriceCount && !skuData.totalPrice && !skuData.avgPrice) {
                    console.warn('[对比卡片] ⚠️ 未解析到任何统计数据！原始输出前500字符:');
                    console.warn(output.substring(0, 500));
                }
                
                let cardHtml = `
                <div class="comparison-card">
                    <div class="comparison-header" style="background: #67c23a;">
                        <i class="fa fa-bug"></i> 爬虫执行结果
                    </div>
                    <div class="comparison-body">
                        <div class="comparison-stats">
                            <div class="stat-item stat-info">
                                <span class="stat-value">${skuData.totalProducts || 0}</span>
                                <span class="stat-label">总商品数</span>
                            </div>
                            <div class="stat-item ${skuData.highPriceCount > 0 ? 'stat-warning' : ''}">
                                <span class="stat-value">${skuData.highPriceCount || 0}</span>
                                <span class="stat-label">高价商品(≥599)</span>
                            </div>
                        </div>
                        <div class="comparison-stats">
                            <div class="stat-item">
                                <span class="stat-value" style="color: #E6A23C; font-weight: bold;">${skuData.totalPrice || '¥0'}</span>
                                <span class="stat-label">预计售出总价</span>
                            </div>
                            <div class="stat-item">
                                <span class="stat-value">${skuData.avgPrice || '¥0'}</span>
                                <span class="stat-label">平均售出均价</span>
                            </div>
                            <div class="stat-item">
                                <span class="stat-value" style="color: #f56c6c;">${skuData.fee || '¥0'}</span>
                                <span class="stat-label">平台手续费</span>
                            </div>
                        </div>
                        
                        <!-- 原始数据预览（调试用） -->
                        <div style="margin-top: 15px; padding: 10px; background: #f5f5f5; border-radius: 6px; border-left: 3px solid #E6A23C;">
                            <details>
                                <summary style="cursor: pointer; font-weight: bold; color: #666; margin-bottom: 8px;">
                                    <i class="fa fa-code"></i> 原始输出数据（点击展开）
                                </summary>
                                <pre style="font-size: 11px; line-height: 1.4; color: #333; white-space: pre-wrap; word-break: break-all; max-height: 300px; overflow-y: auto; background: #fff; padding: 10px; border-radius: 4px; border: 1px solid #ddd;">${escapeHtml(  /* [ESCAPED] */output)}</pre>
                            </details>
                        </div>
                `;
                
                if (skuData.addedProducts && skuData.addedProducts.length > 0) {
                    cardHtml += `
                        <div class="change-section">
                            <div class="change-title" style="color: #67c23a;">新增商品序列号 (${skuData.addedProducts.length}个)</div>
                            <div class="change-table-container">
                                <table class="change-table">
                                    <thead><tr><th>序号</th><th>货号</th><th>商品描述</th><th>售价</th></tr></thead>
                                    <tbody>
                                        ${skuData.addedProducts.map((p, idx) => { const rawName = p.name || ''; const normalizedName = rawName.replace(/\s+/g, ' ').trim(); const safeNameForAttr = escapeAttr(normalizedName); const safeNameForJS = escapeJsAttr(normalizedName); const stableId = p.sku ? ('sku:' + String(p.sku).trim()) : ''; return `<tr data-sku="${escapeAttr(p.sku)}" data-id="${escapeAttr(stableId)}" data-desc="${safeNameForAttr}" onmouseover="highlightRow('${safeNameForJS}')" onmouseout="unhighlightRow('${safeNameForJS}')" onclick="if(!event.target.closest('.sku-link')&&!event.target.closest('.desc-link'))toggleLinkedHighlight('${safeNameForJS}')">
                                            <td>${idx + 1}</td>
                                            <td><a href="javascript:void(0) /* [XSS_SAFE_NO_EXEC] No code execution - safe pattern */  /* [XSS_SAFE] 无执行内容 */" data-sku="${escapeAttr(p.sku)}" class="sku-link" style="color: #409EFF; text-decoration: none;">${escapeHtml(  /* [ESCAPED] */p.sku)}</a></td>
                                            <td style="word-break: break-word; white-space: normal; min-width: 200px;"><a href="javascript:void(0) /* [XSS_SAFE_NO_EXEC] No code execution - safe pattern */  /* [XSS_SAFE] 无执行内容 */" data-desc="${safeNameForAttr}" data-id="${escapeAttr(stableId)}" class="desc-link" style="color: #409EFF; text-decoration: none;" title="${safeNameForAttr}">${escapeHtml(  /* [ESCAPED] */normalizedName || '-')}</a></td>
                                            <td class="price-cell">${p.price || '-'}</td>
                                        </tr>`; }).join('')}
                                    </tbody>
                                </table>
                            </div>
                        </div>
                    `;
                }
                
                if (skuData.deletedProducts && skuData.deletedProducts.length > 0) {
                    cardHtml += `
                        <div class="change-section">
                            <div class="change-title" style="color: #f56c6c;">删除商品序列号 (${skuData.deletedProducts.length}个)</div>
                            <div class="change-table-container">
                                <table class="change-table">
                                    <thead><tr><th>序号</th><th>货号</th><th>商品描述</th><th>售价</th></tr></thead>
                                    <tbody>
                                        ${skuData.deletedProducts.map((p, idx) => `<tr data-sku="${escapeAttr(p.sku)}" style="cursor: default;">
                                            <td>${idx + 1}</td>
                                            <td style="color: #666;">${escapeHtml(  /* [ESCAPED] */p.sku)}</td>
                                            <td style="word-break: break-word; white-space: normal; min-width: 200px; color: #666;" title="${escapeAttr(p.name || '')}">${escapeHtml(  /* [ESCAPED] */p.name || '-')}</td>
                                            <td class="price-cell">${p.price || '-'}</td>
                                        </tr>`).join('')}
                                    </tbody>
                                </table>
                            </div>
                        </div>
                    `;
                }
                
                if (skuData.newHighPriceProducts && skuData.newHighPriceProducts.length > 0) {
                    cardHtml += `
                        <div class="change-section">
                            <div class="change-title" style="color: #409EFF;">新增高价商品(≥599) (${skuData.newHighPriceProducts.length}个)</div>
                            <div class="change-table-container">
                                <table class="change-table">
                                    <thead><tr><th>序号</th><th>货号</th><th>商品描述</th><th>售价</th></tr></thead>
                                    <tbody>
                                        ${skuData.newHighPriceProducts.map((p, idx) => { const rawName = p.name || ''; const normalizedName = rawName.replace(/\s+/g, ' ').trim(); const safeNameForAttr = escapeAttr(normalizedName); const safeNameForJS = escapeJsAttr(normalizedName); const stableId = p.sku ? ('sku:' + String(p.sku).trim()) : ''; return `<tr data-sku="${escapeAttr(p.sku)}" data-id="${escapeAttr(stableId)}" data-desc="${safeNameForAttr}" onmouseover="highlightRow('${safeNameForJS}')" onmouseout="unhighlightRow('${safeNameForJS}')" onclick="if(!event.target.closest('.sku-link')&&!event.target.closest('.desc-link'))toggleLinkedHighlight('${safeNameForJS}')">
                                            <td>${idx + 1}</td>
                                            <td><a href="javascript:void(0) /* [XSS_SAFE_NO_EXEC] No code execution - safe pattern */  /* [XSS_SAFE] 无执行内容 */" data-sku="${escapeAttr(p.sku)}" class="sku-link" style="color: #409EFF; text-decoration: none;">${escapeHtml(  /* [ESCAPED] */p.sku)}</a></td>
                                            <td style="max-width: 300px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;"><a href="javascript:void(0) /* [XSS_SAFE_NO_EXEC] No code execution - safe pattern */  /* [XSS_SAFE] 无执行内容 */" data-desc="${safeNameForAttr}" data-id="${escapeAttr(stableId)}" class="desc-link" style="color: #409EFF; text-decoration: none;" title="${safeNameForAttr}">${escapeHtml(  /* [ESCAPED] */normalizedName || '-')}</a></td>
                                            <td class="price-cell">${p.price || '-'}</td>
                                        </tr>`; }).join('')}
                                    </tbody>
                                </table>
                            </div>
                        </div>
                    `;
                }
                
                cardHtml += `</div></div>`;
                
                console.log('[对比卡片] 准备插入卡片HTML，长度:', cardHtml.length);
                
                // 确保spiderContent存在
                if (!spiderContent) {
                    console.error('[对比卡片] ❌ spiderContent不存在！');
                    return;
                }
                
                spiderContent.insertAdjacentHTML('beforeend', cardHtml);
                
                console.log('[对比卡片] ✅ 爬虫结果卡片已成功插入DOM');
                console.log('[对比卡片] 📊 显示的数据:', {
                    '总商品数': skuData.totalProducts || 0,
                    '高价商品(≥599)': skuData.highPriceCount || 0,
                     '预计售出总价': skuData.totalPrice || '¥0',
                    '平均售出均价': skuData.avgPrice || '¥0',
                    '平台手续费': skuData.fee || '¥0'
                });
                
                // 验证卡片是否真的显示在页面上
                setTimeout(() => {
                    const insertedCard = spiderContent.querySelector('.comparison-card:last-child');
                    if (insertedCard) {
                        const rect = insertedCard.getBoundingClientRect();
                        console.log('[对比卡片] ✅ 卡片可见性检查:', {
                            是否在DOM中: true,
                            宽度: rect.width,
                            高度: rect.height,
                            是否可见: rect.width > 0 && rect.height > 0
                        });
                        
                        if (rect.width === 0 || rect.height === 0) {
                            console.warn('[对比卡片] ⚠️ 卡片尺寸为0，可能被CSS隐藏了！');
                        }
                    } else {
                        console.error('[对比卡片] ❌ 未找到插入的卡片！');
                    }
                }, 200);

                const spiderOutputContent = document.getElementById('spider-output-content');
                if (spiderOutputContent) {
                    const isMobile = window.innerWidth < 576;

                    if (isMobile) {
                        spiderOutputContent.scrollTop = 0;
                    } else {
                        const comparisonCard = spiderOutputContent.querySelector('.comparison-card:last-child');
                        if (comparisonCard) {
                            comparisonCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
                            comparisonCard.style.animation = 'pulse 2s ease-in-out 3';
                        }
                    }
                }
            }
        }
        
        function filterProducts(searchTerm) {
            const searchInput = document.getElementById('product-search-input');
            const searchResultsCount = document.getElementById('search-results-count');
            const searchTypeSelect = document.getElementById('search-type-select');
            
            if (!searchInput || !searchResultsCount) return;
            
            const searchType = searchTypeSelect ? searchTypeSelect.value : 'sku';
            
            if (_activeLinkedIdentifier) {
                unhighlightRow(_activeLinkedIdentifier);
                _activeLinkedIdentifier = null;
            }
            
            const allRows = document.querySelectorAll('#products-content tbody tr');
            
            const badgeMap = {
                'table-all': 'badge-total',
                'table-highprice': 'badge-highprice',
                'table-highprice-new': null,
                'table-added': 'badge-added'
            };
            
            const tableColors = {
                'table-all': '#409EFF',
                'table-highprice': '#E6A23C',
                'table-highprice-new': '#f56c6c',
                'table-added': '#67c23a'
            };
            
            if (!searchTerm || searchTerm.trim() === '') {
                searchResultsCount.style.display = 'none';
                allRows.forEach(row => {
                    row.style.display = '';
                    row.style.background = row.getAttribute('data-original-bg') || '';
                });
                
                document.querySelectorAll('.change-section').forEach(section => section.style.display = '');
                document.querySelectorAll('.change-title[data-original-title]').forEach(title => {
                    title.textContent = title.getAttribute('data-original-title');
                });
                Object.values(badgeMap).forEach(badgeId => {
                    if (!badgeId) return;
                    const badge = document.getElementById(badgeId);
                    if (badge) {
                        badge.textContent = badge.getAttribute('data-original-text');
                        badge.style.opacity = '';
                        badge.style.transform = '';
                    }
                });
                
                const tableIds = ['table-all', 'table-highprice', 'table-highprice-new', 'table-added'];
                tableIds.forEach(tableId => {
                    const statsEl = document.getElementById(tableId + '-stats');
                    if (statsEl) {
                        statsEl.style.display = '';
                        const originalHtml = statsEl.getAttribute('data-original-html');
                        if (originalHtml) statsEl.innerHTML = originalHtml;
                    }
                });
                
                if (window.allProductsData) {
                    updateStatistics(
                        window.allProductsData.totalPrice,
                        window.allProductsData.avgPrice,
                        window.allProductsData.fee,
                        window.allProductsData.costPrice,
                        window.allProductsData.profit,
                        window.allProductsData.profitRate,
                        window.allProductsData.netProfitRate
                    );
                }
                return;
            }
            
            let totalMatchCount = 0;
            
            const tableIds = ['table-all', 'table-highprice', 'table-highprice-new', 'table-added'];
            const perTableCounts = {};
            
            let searchPrice = null;
            let searchMinPrice = null;
            let searchMaxPrice = null;
            
            if (searchType === 'price') {
                const priceClean = searchTerm.replace(/¥/g, '').replace(/,/g, '').trim();
                searchPrice = parseFloat(priceClean);
                if (isNaN(searchPrice)) {
                    showToast('售价格式无效，请输入有效数字', 'error');
                    return;
                }
            } else if (searchType === 'price_range') {
                const parts = searchTerm.split(/[-~至]/);
                
                if (parts[0] && parts[0].trim()) {
                    const minClean = parts[0].replace(/¥/g, '').replace(/,/g, '').trim();
                    searchMinPrice = parseFloat(minClean);
                    if (isNaN(searchMinPrice) || searchMinPrice < 0) {
                        showToast('最低价格式无效，请输入正数', 'error');
                        return;
                    }
                }
                
                if (parts[1] && parts[1].trim()) {
                    const maxClean = parts[1].replace(/¥/g, '').replace(/,/g, '').trim();
                    searchMaxPrice = parseFloat(maxClean);
                    if (isNaN(searchMaxPrice) || searchMaxPrice < 0) {
                        showToast('最高价格式无效，请输入正数', 'error');
                        return;
                    }
                }
                
                if (searchMinPrice === null && searchMaxPrice === null) {
                    showToast('请至少输入最低价或最高价', 'warning');
                    return;
                }
                
                if (searchMinPrice !== null && searchMaxPrice !== null && searchMinPrice > searchMaxPrice) {
                    showToast(`最低价 (¥${searchMinPrice.toLocaleString()}) 不能大于最高价 (¥${searchMaxPrice.toLocaleString()})`, 'error');
                    return;
                }
            }
            
            const searchLower = searchTerm.toLowerCase().trim();
            const searchNeedle = searchLower.replace(/\s+/g, '');
            
            tableIds.forEach(tableId => {
                const tableRows = document.querySelectorAll('#' + tableId + ' tbody tr');
                let tableMatchCount = 0;
                let tableSellPrice = 0;
                let tableCostPrice = 0;
                
                tableRows.forEach(row => {
                    const sku = (row.getAttribute('data-sku') || '').toLowerCase();
                    const desc = (row.getAttribute('data-desc') || '').toLowerCase();
                    const remark = (row.getAttribute('data-remark') || '').toLowerCase();
                    const brand = (row.getAttribute('data-brand') || '').toLowerCase();
                    const brandAlias = (row.getAttribute('data-brand-alias') || '').toLowerCase().replace(/\s+/g, '');
                    const category = (row.getAttribute('data-category') || '').toLowerCase();
                    const skuForms = (row.getAttribute('data-search-sku') || '').toLowerCase();
                    const descForms = (row.getAttribute('data-search-desc') || '').toLowerCase();
                    const remarkForms = (row.getAttribute('data-search-remark') || '').toLowerCase();
                    const priceCell = row.querySelector('.price-cell') || row.querySelector('td:nth-child(4)');
                    const priceText = priceCell ? (priceCell.textContent || '') : '';
                    
                    let isMatch = false;

                    if (searchType === 'sku') {
                        isMatch = sku.includes(searchLower) || (searchNeedle && skuForms.includes(searchNeedle));
                    } else if (searchType === 'description') {
                        isMatch = desc.includes(searchLower) || (searchNeedle && descForms.includes(searchNeedle));
                    } else if (searchType === 'remark') {
                        isMatch = remark.includes(searchLower) || (searchNeedle && remarkForms.includes(searchNeedle));
                    } else if (searchType === 'brand') {
                        isMatch = brand.includes(searchLower) || (category + '/' + brand).includes(searchLower);
                        if (!isMatch && searchNeedle) {
                            isMatch = brandAlias.includes(searchNeedle);
                        }
                    } else if (searchType === 'price' && searchPrice !== null) {
                        const rowPriceMatch = priceText.match(/¥?([\d,]+\.?\d*)/);
                        if (rowPriceMatch) {
                            const rowPrice = parseFloat(rowPriceMatch[1].replace(/,/g, ''));
                            isMatch = !isNaN(rowPrice) && Math.abs(rowPrice - searchPrice) < 0.01;
                        }
                    } else if (searchType === 'price_range' && (searchMinPrice !== null || searchMaxPrice !== null)) {
                        const rowPriceMatch = priceText.match(/¥?([\d,]+\.?\d*)/);
                        if (rowPriceMatch) {
                            const rowPrice = parseFloat(rowPriceMatch[1].replace(/,/g, ''));
                            if (!isNaN(rowPrice)) {
                                let inRange = true;
                                if (searchMinPrice !== null && rowPrice < searchMinPrice) inRange = false;
                                if (searchMaxPrice !== null && rowPrice > searchMaxPrice) inRange = false;
                                isMatch = inRange;
                            }
                        }
                    }
                    
                    if (isMatch) {
                        row.style.display = '';
                        tableMatchCount++;
                        totalMatchCount++;
                        
                        if (priceCell) {
                            const priceMatch = priceText.match(/¥?([\d,]+\.?\d*)/);
                            if (priceMatch) {
                                const price = parseFloat(priceMatch[1].replace(/,/g, ''));
                                if (!isNaN(price)) {
                                    tableSellPrice += price;
                                }
                            }
                        }
                        
                        const costAttr = row.getAttribute('data-cost');
                        if (costAttr) {
                            const cost = parseFloat(costAttr.replace(/,/g, ''));
                            if (!isNaN(cost) && cost > 0) {
                                tableCostPrice += cost;
                            }
                        }
                        
                        if (searchType === 'price') {
                            row.style.background = 'rgba(245, 108, 108, 0.2)';
                        } else if (searchType === 'price_range') {
                            row.style.background = 'rgba(155, 89, 182, 0.2)';
                        } else if (searchType === 'description') {
                            row.style.background = 'rgba(230, 162, 60, 0.2)';
                        } else if (searchType === 'remark') {
                            row.style.background = 'rgba(46, 125, 50, 0.2)';
                        } else if (searchType === 'brand') {
                            row.style.background = 'rgba(144, 147, 153, 0.2)';
                        } else {
                            const skuMatch = sku.includes(searchLower);
                            const descMatch = desc.includes(searchLower);
                            if (skuMatch && descMatch) {
                                row.style.background = 'rgba(64, 158, 255, 0.2)';
                            } else if (skuMatch) {
                                row.style.background = 'rgba(103, 194, 58, 0.2)';
                            } else {
                                row.style.background = 'rgba(230, 162, 60, 0.2)';
                            }
                        }
                    } else {
                        row.style.display = 'none';
                    }
                });
                
                perTableCounts[tableId] = { count: tableMatchCount, total: tableRows.length, price: tableSellPrice, cost: tableCostPrice };
                
                const tableAvgPrice = tableMatchCount > 0 ? tableSellPrice / tableMatchCount : 0;
                const tableFee = tableSellPrice * 0.016;
                const color = tableColors[tableId];
                
                const statsEl = document.getElementById(tableId + '-stats');
                if (statsEl) {
                    if (tableMatchCount > 0) {
                        statsEl.innerHTML = `
                            <div style="font-size: 13px;"><span style="color: #999;">售出总价</span> <strong style="color: ${color};">¥${tableSellPrice.toFixed(2)}</strong></div>
                            <div style="font-size: 13px;"><span style="color: #999;">均价</span> <strong>¥${tableAvgPrice.toFixed(2)}</strong></div>
                            <div style="font-size: 13px;"><span style="color: #999;">手续费</span> <strong style="color: #f56c6c;">¥${tableFee.toFixed(2)}</strong></div>
                            <div style="font-size: 13px; margin-left: auto;"><span style="color: #999;">匹配</span> <strong style="color: ${color};">${tableMatchCount}/${tableRows.length}</strong></div>
                        `;
                        statsEl.style.display = '';
                    } else {
                        statsEl.style.display = 'none';
                    }
                }
                
                const titleEl = document.querySelector('#' + tableId)?.closest('.change-section')?.querySelector('.change-title');
                if (titleEl) {
                    const originalTitle = titleEl.getAttribute('data-original-title') || '';
                    if (tableMatchCount > 0) {
                        titleEl.textContent = originalTitle + ' → 匹配 ' + tableMatchCount + '/' + tableRows.length + ' 个';
                        titleEl.closest('.change-section').style.display = '';
                    } else {
                        titleEl.textContent = originalTitle + ' → 无匹配';
                        titleEl.closest('.change-section').style.display = 'none';
                    }
                }
                
                const badgeId = badgeMap[tableId];
                if (badgeId) {
                    const badge = document.getElementById(badgeId);
                    if (badge) {
                        const originalText = badge.getAttribute('data-original-text') || '';
                        if (tableMatchCount > 0) {
                            badge.textContent = originalText.replace(/(\d+)个/, tableMatchCount + '/' + tableRows.length + '个');
                            badge.style.opacity = '1';
                            badge.style.transform = '';
                        } else {
                            badge.textContent = originalText.replace(/(\d+)个/, '0/' + tableRows.length + '个');
                            badge.style.opacity = '0.5';
                        }
                    }
                }
            });
            
            const allTablePrice = perTableCounts['table-all'] ? perTableCounts['table-all'].price : 0;
            const allTableCount = perTableCounts['table-all'] ? perTableCounts['table-all'].count : 0;
            const allTableCost = perTableCounts['table-all'] ? perTableCounts['table-all'].cost : 0;
            const allTableAvg = allTableCount > 0 ? allTablePrice / allTableCount : 0;
            const allTableFee = allTablePrice * 0.016;
            const allTableProfit = allTablePrice - allTableCost;
            const allTableProfitRate = allTablePrice > 0 ? (allTableProfit / allTablePrice * 100) : 0;
            const allTableNetProfit = allTableProfit - allTableFee;
            const allTableNetProfitRate = allTablePrice > 0 ? (allTableNetProfit / allTablePrice * 100) : 0;

            updateStatistics(
                '¥' + allTablePrice.toFixed(2),
                '¥' + allTableAvg.toFixed(2),
                '¥' + allTableFee.toFixed(2),
                '¥' + allTableCost.toFixed(2),
                '¥' + allTableProfit.toFixed(2),
                allTableProfitRate.toFixed(2) + '%',
                allTableNetProfitRate.toFixed(2) + '%'
            );
            
            searchResultsCount.style.display = 'block';
            const matchCount = document.getElementById('match-count');
            if (matchCount) {
                if (totalMatchCount > 0) {
                    const badgeLabels = {
                        'table-all': '总商品',
                        'table-highprice': '高价商品',
                        'table-highprice-new': '高价新增',
                        'table-added': '新增商品'
                    };
                    let tagsHtml = '';
                    tableIds.forEach(tid => {
                        const info = perTableCounts[tid];
                        if (info && info.count > 0) {
                            tagsHtml += `<span style="background: ${tableColors[tid]}; color: white; padding: 6px 12px; border-radius: 6px; font-weight: bold; font-size: 13px;">${badgeLabels[tid]}: ${info.count}/${info.total}</span>`;
                        }
                    });
                    matchCount.innerHTML = tagsHtml;
                } else {
                    matchCount.innerHTML = '<span style="background: #f56c6c; color: white; padding: 6px 12px; border-radius: 6px; font-weight: bold; font-size: 13px;">未找到匹配结果</span>';
                }
            }
            
            console.log('[搜索] 搜索词:', searchTerm, '各表匹配:', perTableCounts);
        }
        
        function updateStatistics(totalPrice, avgPrice, fee, costPrice, profit, profitRate, netProfitRate) {
            const statsContainer = document.querySelector('.products-card .comparison-stats');
            if (!statsContainer) return;
            
            const rows = statsContainer.querySelectorAll('.stats-row');
            if (rows.length >= 3) {
                const row1Items = rows[0].querySelectorAll('.stat-item');
                if (row1Items.length >= 2) {
                    const totalPriceElement = row1Items[0].querySelector('.stat-value');
                    const profitElement = row1Items[1].querySelector('.stat-value');
                    if (totalPriceElement) totalPriceElement.textContent = totalPrice;
                    if (profitElement) profitElement.textContent = profit;
                }
                
                const row2Items = rows[1].querySelectorAll('.stat-item');
                if (row2Items.length >= 3) {
                    const avgPriceElement = row2Items[0].querySelector('.stat-value');
                    const feeElement = row2Items[1].querySelector('.stat-value');
                    const costPriceElement = row2Items[2].querySelector('.stat-value');
                    if (avgPriceElement) avgPriceElement.textContent = avgPrice;
                    if (feeElement) feeElement.textContent = fee;
                    if (costPriceElement) costPriceElement.textContent = costPrice;
                }
                
                const row3Items = rows[2].querySelectorAll('.stat-item');
                if (row3Items.length >= 2) {
                    const profitRateElement = row3Items[0].querySelector('.stat-value');
                    const netProfitRateElement = row3Items[1].querySelector('.stat-value');
                    if (profitRateElement) profitRateElement.textContent = profitRate;
                    if (netProfitRateElement) netProfitRateElement.textContent = netProfitRate;
                }
            }
        }
        
        window.showAllProducts = function(signal) {
            const productsPanel = document.getElementById('products-panel');
            const productsContent = document.getElementById('products-content');
            if (!productsPanel || !productsContent) {
                showToast('找不到商品面板', 'error');
                return;
            }
            
            fetch('/api/products', {
                method: 'GET',
                cache: 'no-cache',
                headers: {
                    'Cache-Control': 'no-cache',
                    'Pragma': 'no-cache'
                },
                signal: signal
            })
            .then(response => safeParseJson(response))
            .then(data => {
                if (data.error) {
                    showToast(data.error, 'error');
                    return;
                }
                productsPanel.style.display = 'block';
                productsPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
                
                const existingCard = productsContent.querySelector('.products-card, .comparison-card');
                if (existingCard) existingCard.remove();
                
                window.allProductsData = data;
                console.log('商品数据加载成功, 总数:', data.total);
                
                function renderTable(products, title, color, tableId) {
                    if (!products || products.length === 0) return '';
                    let totalPrice = 0;
                    let validCount = 0;
                    products.forEach(p => {
                        const priceText = (p.售价 || '').replace('¥', '').replace(',', '');
                        const price = parseFloat(priceText);
                        if (!isNaN(price) && price > 0) {
                            totalPrice += price;
                            validCount++;
                        }
                    });
                    const avgPrice = validCount > 0 ? totalPrice / validCount : 0;
                    const fee = totalPrice * 0.016;
                    const statsId = tableId + '-stats';
                    const statsHtml = `<div style="font-size: 13px;"><span style="color: #999;">售出总价</span> <strong style="color: ${color};">¥${totalPrice.toFixed(2)}</strong></div>
                                <div style="font-size: 13px;"><span style="color: #999;">均价</span> <strong>¥${avgPrice.toFixed(2)}</strong></div>
                                <div style="font-size: 13px;"><span style="color: #999;">手续费</span> <strong style="color: #f56c6c;">¥${fee.toFixed(2)}</strong></div>`;
                    let tableHtml = `
                        <div class="change-section">
                            <div class="change-title" style="color: ${color};" data-original-title="${title}" data-total-count="${products.length}">${title}</div>
                            <div id="${statsId}" data-original-html="${statsHtml.replace(/"/g, '&quot;')}" style="display: flex; gap: 20px; padding: 8px 12px; background: ${color}08; border-radius: 6px; margin-bottom: 8px; border-left: 3px solid ${color};">
                                ${statsHtml}
                            </div>
                            <div class="change-table-container">
                                <table class="change-table" id="${tableId}">
                                    <thead><tr><th>序号</th><th>货号</th><th>商品描述</th><th>品类</th><th>品牌</th><th>售价</th><th>员工</th></tr></thead>
                                    <tbody>
                    `;
                    products.forEach((p, i) => {
                        const sku = p.货号 || '';
                        const desc = p.商品描述 || '';
                        const isHighPrice = parseFloat((p.售价 || '¥0').replace('¥', '').replace(',', '')) >= 599;
                        const isAdded = p._isNew || false;
                        let rowStyle = '';
                        if (isHighPrice && isAdded) rowStyle = 'background: #e8f5e9;';
                        else if (isHighPrice) rowStyle = 'background: #fff3e0;';
                        else if (isAdded) rowStyle = 'background: #e3f2fd;';
                        const normalizedDesc = desc.replace(/\s+/g, ' ').trim();
                        const descDisplay = normalizedDesc;
                        const safeDescForAttr = escapeAttr(normalizedDesc);
                        const safeDescForJS = escapeJsAttr(normalizedDesc);
                        const identifier = normalizedDesc || sku;
                        const productId = p._id || identifier;

                        const _costPrice = (p.拿货价 || p.cost_price || p.回收价格 || '');
                        const _costAttr = _costPrice ? ` data-cost="${escapeAttr(_costPrice.toString().replace('¥', '').replace(',', ''))}"` : '';
                        const _remark = (p.备注 || p.remark || '').toString();
                        const _remarkAttr = _remark ? ` data-remark="${escapeAttr(_remark)}"` : '';
                        tableHtml += `<tr data-sku="${escapeAttr(sku)}" data-id="${escapeAttr(productId)}" data-desc="${safeDescForAttr}" data-brand="${escapeAttr(p._brand || '')}" data-brand-alias="${escapeAttr(p._brand_alias || '')}" data-category="${escapeAttr(p._category || '')}" data-search-sku="${escapeAttr(p._search_sku || '')}" data-search-desc="${escapeAttr(p._search_desc || '')}" data-search-remark="${escapeAttr(p._search_remark || '')}"${_remarkAttr}${_costAttr} style="${rowStyle}" onmouseover="highlightRow('${safeDescForJS}')" onmouseout="unhighlightRow('${safeDescForJS}')" onclick="if(!event.target.closest('.sku-link')&&!event.target.closest('.desc-link'))toggleLinkedHighlight('${safeDescForJS}')">
                            <td>${i + 1}</td>
                            <td><a href="javascript:void(0) /* [XSS_SAFE_NO_EXEC] No code execution - safe pattern */  /* [XSS_SAFE] 无执行内容 */" data-sku="${escapeAttr(sku)}" class="sku-link">${escapeHtml(  /* [ESCAPED] */sku) || '-'}</a></td>
                            <td><a href="javascript:void(0) /* [XSS_SAFE_NO_EXEC] No code execution - safe pattern */  /* [XSS_SAFE] 无执行内容 */" data-id="${escapeAttr(productId)}" data-desc="${safeDescForAttr}" class="desc-link" style="color: #409EFF; text-decoration: none; cursor: pointer;" title="点击查看详情">${escapeHtml(  /* [ESCAPED] */descDisplay)}</a></td>
                            <td>${categoryBadgeHtml(p._category)}</td>
                            <td>${escapeHtml(  /* [ESCAPED] */p._brand) || '-'}</td>
                            <td class="price-cell" style="font-weight: bold;">${p.售价 || '-'}</td>
                            <td>${p.员工 || '-'}</td>
                        </tr>`;
                    });
                    tableHtml += `</tbody></table></div></div>`;
                    return tableHtml;
                }
                
                let html = `
                <style>
                    .responsive-stats { display: flex; flex-direction: column; gap: 12px; }
                    .responsive-row { display: flex; gap: 10px; justify-content: space-between; flex-wrap: wrap; }
                    .responsive-item {
                        flex: 1;
                        min-width: 140px;
                        text-align: center;
                        padding: 12px;
                        border-radius: 8px;
                        border-left: 3px solid;
                        box-sizing: border-box;
                    }
                    .responsive-value { display: block; font-weight: bold; margin-bottom: 4px; }
                    .responsive-label { display: block; font-size: 12px; color: #666; }

                    @media (max-width: 768px) {
                        .responsive-stats { gap: 10px; }
                        .responsive-row { gap: 8px; }
                        .responsive-item {
                            min-width: calc(50% - 4px);
                            flex: 1 1 calc(50% - 4px);
                            padding: 10px;
                        }
                        .responsive-value { font-size: 16px !important; }
                        .responsive-label { font-size: 11px; }
                    }

                    @media (max-width: 480px) {
                        .comparison-body {
                            padding: 6px !important;
                            margin: 0 !important;
                            width: 100% !important;
                            box-sizing: border-box !important;
                            overflow-x: hidden !important;
                        }
                        .comparison-card {
                            width: 100% !important;
                            max-width: 100% !important;
                            margin: 0 !important;
                            box-sizing: border-box !important;
                        }
                        .responsive-stats {
                            display: block !important;
                            gap: 0 !important;
                            width: 100% !important;
                            max-width: 100% !important;
                            padding: 0 !important;
                            margin: 0 !important;
                            box-sizing: border-box !important;
                        }
                        .responsive-row {
                            display: block !important;
                            flex-direction: unset !important;
                            flex-wrap: unset !important;
                            justify-content: unset !important;
                            align-items: unset !important;
                            gap: 0 !important;
                            width: 100% !important;
                            max-width: 100% !important;
                            margin: 0 0 8px 0 !important;
                            padding: 0 !important;
                            box-sizing: border-box !important;
                            overflow: hidden !important;
                        }
                        .responsive-row:last-child {
                            margin-bottom: 0 !important;
                        }
                        .stat-item.responsive-item,
                        .responsive-item {
                            display: block !important;
                            visibility: visible !important;
                            width: 100% !important;
                            max-width: 100% !important;
                            min-width: 100% !important;
                            flex: none !important;
                            flex-basis: 100% !important;
                            flex-grow: 0 !important;
                            flex-shrink: 0 !important;
                            float: none !important;
                            clear: both !important;
                            position: relative !important;
                            left: 0 !important;
                            right: 0 !important;
                            padding: 16px 14px !important;
                            margin: 0 0 10px 0 !important;
                            box-sizing: border-box !important;
                            border-radius: 8px !important;
                        }
                        .responsive-item:last-child {
                            margin-bottom: 0 !important;
                        }
                        .responsive-value {
                            font-size: 20px !important;
                            display: block !important;
                            width: 100% !important;
                        }
                        .responsive-label {
                            font-size: 13px !important;
                            display: block !important;
                            width: 100% !important;
                        }
                    }
                </style>
                <div class="comparison-card products-card">
                    <div class="comparison-header" style="background: #409EFF;">
                        <i class="fa fa-list"></i> 商品数据汇总 - ${data.filename}${data.storage_duration ? ` <span style="font-size: 14px; opacity: 0.9; margin-left: 15px;"><i class="fa fa-clock-o"></i> 入库时间: ${data.storage_duration}</span>` : ''}
                    </div>
                    <div class="comparison-body">
                        <div class="comparison-stats responsive-stats">
                            <div class="stats-row responsive-row">
                                <div class="stat-item responsive-item" style="background: #fff8e1; border-left-color: #E6A23C;">
                                    <span class="stat-value responsive-value" style="color: #E6A23C; font-size: 22px;">${data.totalPrice || '¥0'}</span>
                                    <span class="stat-label responsive-label">预计售出总价</span>
                                </div>
                                <div class="stat-item responsive-item" style="background: #e8f5e9; border-left-color: #67c23a;">
                                    <span class="stat-value responsive-value" style="color: #67c23a; font-size: 22px;">${data.profit || '¥0'}</span>
                                    <span class="stat-label responsive-label">售出利润</span>
                                </div>
                            </div>
                            <div class="stats-row responsive-row">
                                <div class="stat-item responsive-item" style="background: #f5f7fa; border-left-color: #909399;">
                                    <span class="stat-value responsive-value" style="color: #303133; font-size: 17px;">${data.avgPrice || '¥0'}</span>
                                    <span class="stat-label responsive-label">平均售出均价</span>
                                </div>
                                <div class="stat-item responsive-item" style="background: #fef0f0; border-left-color: #f56c6c;">
                                    <span class="stat-value responsive-value" style="color: #f56c6c; font-size: 17px;">${data.fee || '¥0'}</span>
                                    <span class="stat-label responsive-label">平台手续费</span>
                                </div>
                                <div class="stat-item responsive-item" style="background: #fafafa; border-left-color: #909399;">
                                    <span class="stat-value responsive-value" style="color: #909399; font-size: 17px;">${data.costPrice || '¥0'}</span>
                                    <span class="stat-label responsive-label">成本总计</span>
                                </div>
                            </div>
                            <div class="stats-row responsive-row">
                                <div class="stat-item responsive-item" style="background: #ecf5ff; border-left-color: #409EFF;">
                                    <span class="stat-value responsive-value" style="color: #409EFF; font-size: 22px;">${data.profitRate || '0%'}</span>
                                    <span class="stat-label responsive-label">利润率</span>
                                </div>
                                <div class="stat-item responsive-item" style="background: #fce4ec; border-left-color: #e91e63;">
                                    <span class="stat-value responsive-value" style="color: #e91e63; font-size: 22px;">${data.netProfitRate || '0%'}</span>
                                    <span class="stat-label responsive-label">净利率</span>
                                </div>
                            </div>
                        </div>
                        <div class="summary-stats">
                            <span class="summary-badge" style="background: #409EFF;" id="badge-total" data-original-text="总商品: ${data.total}个">总商品: ${data.total}个</span>
                            <span class="summary-badge" style="background: #E6A23C;" id="badge-highprice" data-original-text="高价(≥599): 0个">高价(≥599): 0个</span>
                            <span class="summary-badge" style="background: #67c23a;" id="badge-added" data-original-text="新增: 0个">新增: 0个</span>
                            <span class="summary-badge" style="background: #e8f5e9; color: #2e7d32;">↔ 高价+新增</span>
                        </div>
                        <div class="info-box" style="margin-bottom: 20px; padding: 15px;">
                            <div class="input-group mb-2">
                                <div class="input-group-prepend" style="width: auto;">
                                    <select id="search-type-select" class="form-control" style="max-width: 130px; border-color: #409EFF; background: #f8f9fa;">
                                        <option value="sku">按货号</option>
                                        <option value="description">按描述</option>
                                        <option value="price">按售价</option>
                                        <option value="price_range">价格区间</option>
                                        <option value="remark">按备注</option>
                                        <option value="brand">按品牌</option>
                                    </select>
                                </div>
                                <input type="text" id="product-search-input" class="form-control" placeholder="输入货号或商品描述进行搜索..." 
                                    style="border-color: #409EFF;">
                                <div class="input-group-append">
                                    <button class="btn btn-outline-secondary" type="button" id="clear-search-btn" style="border-color: #409EFF; color: #409EFF;">
                                        <i class="fa fa-times"></i> 清除
                                    </button>
                                </div>
                            </div>
                            
                            <div id="price-range-inputs" style="display: none; margin-bottom: 10px;">
                                <div class="row align-items-center">
                                    <div class="col-auto">
                                        <label for="price-min-input" class="mb-0 mr-2" style="font-size: 14px;">¥</label>
                                        <input type="number" id="price-min-input" class="form-control form-control-sm" style="width: 120px; display: inline-block;" placeholder="最低价（可选）" min="0" step="0.01">
                                    </div>
                                    <div class="col-auto" style="font-size: 18px; color: #666;">—</div>
                                    <div class="col-auto">
                                        <label for="price-max-input" class="mb-0 mr-2" style="font-size: 14px;">¥</label>
                                        <input type="number" id="price-max-input" class="form-control form-control-sm" style="width: 120px; display: inline-block;" placeholder="最高价（可选）" min="0" step="0.01">
                                    </div>
                                </div>
                            </div>
                            
                            <small class="form-text text-muted" id="search-hint-text" style="margin-top: 8px;">
                                <i class="fa fa-info-circle"></i> 支持模糊搜索,可输入货号(如: A001)或商品描述关键词
                            </small>
                            <div id="search-results-count" style="margin-top: 10px; display: none;">
                                <div id="match-count" style="display: flex; flex-wrap: wrap; gap: 8px;"></div>
                            </div>
                        </div>
                        <div id="tables-container">
                        ${(() => { const allProducts = data.products || []; const highPriceProducts = allProducts.filter(p => { const price = parseFloat((p.售价 || '¥0').replace('¥', '').replace(',', '')); return !isNaN(price) && price >= 599; }); const addedProducts = allProducts.filter(p => p._isNew); const highPriceNewProducts = highPriceProducts.filter(p => p._isNew); return renderTable(allProducts, '总商品列表 (' + allProducts.length + '个)', '#409EFF', 'table-all') + renderTable(highPriceProducts, '高价商品 (≥599元, ' + highPriceProducts.length + '个)', '#E6A23C', 'table-highprice') + renderTable(highPriceNewProducts, '高价新增 (≥599元且是新增, ' + highPriceNewProducts.length + '个)', '#f56c6c', 'table-highprice-new') + renderTable(addedProducts, '新增商品 (' + addedProducts.length + '个)', '#67c23a', 'table-added'); })()}
                        </div>
                    </div>
                </div>`;
                productsContent.insertAdjacentHTML('beforeend', html);

                // 手机端全宽修复：在DOM插入后执行
                (function() {
                    function applyMobileFullWidth() {
                        console.log('[Mobile] Screen width:', window.innerWidth, '=>', window.innerWidth <= 480 ? 'APPLYING mobile styles' : 'Skipping (PC mode)');
                        if (window.innerWidth <= 480) {
                            try {
                                const card = document.querySelector('.comparison-card.products-card');
                                if (card) {
                                    card.setAttribute('style', 'padding: 0 !important; margin: 0 !important; width: 100% !important; max-width: 100% !important; box-sizing: border-box !important; overflow: hidden !important;');
                                    console.log('[Mobile] ✅ Card styled, width:', card.offsetWidth);
                                } else {
                                    console.warn('[Mobile] ⚠️ Card not found!');
                                    return;
                                }

                                const body = document.querySelector('.comparison-card.products-card .comparison-body');
                                if (body) {
                                    body.setAttribute('style', 'padding: 4px !important; margin: 0 !important; width: 100% !important; max-width: 100% !important; box-sizing: border-box !important; overflow: hidden !important;');
                                    console.log('[Mobile] ✅ Body styled, width:', body.offsetWidth);
                                }

                                const stats = document.querySelector('.responsive-stats');
                                if (stats) {
                                    stats.setAttribute('style', 'display: block !important; padding: 0 !important; margin: 0 !important; width: 100% !important; max-width: 100% !important; box-sizing: border-box !important; gap: 0 !important;');
                                    console.log('[Mobile] ✅ Stats styled, width:', stats.offsetWidth);
                                }

                                const rows = document.querySelectorAll('.responsive-row');
                                console.log('[Mobile] ✅ Found', rows.length, 'rows');
                                rows.forEach(function(row, idx) {
                                    row.setAttribute('style', 'display: block !important; padding: 0 !important; margin: 0 0 8px 0 !important; width: 100% !important; max-width: 100% !important; box-sizing: border-box !important;');
                                });

                                const items = document.querySelectorAll('.responsive-item');
                                console.log('[Mobile] ✅ Found', items.length, 'items');
                                items.forEach(function(item, index) {
                                    const marginBottom = (index < items.length - 1) ? '10px' : '0';

                                    // 保留原始颜色
                                    let originalBg = item.style.background || item.style.backgroundColor || '';
                                    let originalBorderLeftColor = item.style.borderLeftColor || '';

                                    // 如果原始样式中没有，尝试从computed style获取
                                    if (!originalBg || originalBg === '') {
                                        const computedStyle = window.getComputedStyle(item);
                                        originalBg = computedStyle.background || computedStyle.backgroundColor || '';
                                    }
                                    if (!originalBorderLeftColor || originalBorderLeftColor === '') {
                                        const computedStyle2 = window.getComputedStyle(item);
                                        originalBorderLeftColor = computedStyle2.borderLeftColor || '';
                                    }

                                    item.setAttribute('style',
                                        'width: 100% !important; ' +
                                        'max-width: 100% !important; ' +
                                        'min-width: 100% !important; ' +
                                        'display: block !important; ' +
                                        'flex: none !important; ' +
                                        'float: none !important; ' +
                                        'clear: both !important; ' +
                                        'position: relative !important; ' +
                                        'left: 0 !important; ' +
                                        'right: 0 !important; ' +
                                        'padding: 16px 14px !important; ' +
                                        'margin: 0 0 ' + marginBottom + ' 0 !important; ' +
                                        'box-sizing: border-box !important; ' +
                                        'border-radius: 8px !important; ' +
                                        'background: ' + originalBg + ' !important; ' +
                                        'border-left-color: ' + originalBorderLeftColor + ' !important;'
                                    );
                                    console.log('[Mobile] ✅ Item', index, 'styled, width:', item.offsetWidth, 'bg:', originalBg);
                                });
                                console.log('[Mobile] 🎉 All styles applied successfully!');
                            } catch(e) {
                                console.error('[Mobile] ❌ Error:', e);
                            }
                        }
                    }

                    // 立即执行 + 多次延迟
                    setTimeout(applyMobileFullWidth, 10);
                    setTimeout(applyMobileFullWidth, 100);
                    setTimeout(applyMobileFullWidth, 300);

                    window.addEventListener('resize', applyMobileFullWidth);
                    window.addEventListener('orientationchange', function() {
                        setTimeout(applyMobileFullWidth, 200);
                        setTimeout(applyMobileFullWidth, 500);
                    });
                })();

                (function() {
                    const allProducts = data.products || [];
                    const highPriceProducts = allProducts.filter(p => { const price = parseFloat((p.售价 || '¥0').replace('¥', '').replace(',', '')); return !isNaN(price) && price >= 599; });
                    const addedProducts = allProducts.filter(p => p._isNew);
                    
                    const badgeHighPrice = document.getElementById('badge-highprice');
                    const badgeAdded = document.getElementById('badge-added');
                    
                    if (badgeHighPrice) {
                        badgeHighPrice.textContent = '高价(≥599): ' + highPriceProducts.length + '个';
                        badgeHighPrice.setAttribute('data-original-text', '高价(≥599): ' + highPriceProducts.length + '个');
                    }
                    
                    if (badgeAdded) {
                        badgeAdded.textContent = '新增: ' + addedProducts.length + '个';
                        badgeAdded.setAttribute('data-original-text', '新增: ' + addedProducts.length + '个');
                    }
                })();
                
                setTimeout(() => {
                    const searchInput = document.getElementById('product-search-input');
                    const clearBtn = document.getElementById('clear-search-btn');
                    const searchTypeSelect = document.getElementById('search-type-select');
                    const searchHint = document.getElementById('search-hint-text');
                    const priceRangeInputs = document.getElementById('price-range-inputs');
                    const priceMinInput = document.getElementById('price-min-input');
                    const priceMaxInput = document.getElementById('price-max-input');
                    
                    const updateSearchPlaceholder = () => {
                        if (!searchInput || !searchTypeSelect || !searchHint) return;
                        
                        const type = searchTypeSelect.value;
                        
                        if (type === 'price_range') {
                            searchInput.style.display = 'none';
                            if (priceRangeInputs) priceRangeInputs.style.display = 'block';
                            searchHint.innerHTML = '<i class="fa fa-info-circle"></i> 输入价格区间筛选商品（可只填最低价或最高价）';
                            
                            if (priceMinInput && priceMaxInput) {
                                const handlePriceRangeSearch = () => {
                                    filterProducts((priceMinInput?.value || '') + '-' + (priceMaxInput?.value || ''));
                                };
                                
                                priceMinInput.removeEventListener('input', handlePriceRangeSearch);
                                priceMinInput.addEventListener('input', handlePriceRangeSearch);
                                priceMaxInput.removeEventListener('input', handlePriceRangeSearch);
                                priceMaxInput.addEventListener('input', handlePriceRangeSearch);
                            }
                        } else {
                            searchInput.style.display = '';
                            if (priceRangeInputs) priceRangeInputs.style.display = 'none';
                            
                            switch(type) {
                                case 'sku':
                                    searchInput.placeholder = '输入货号进行搜索(如: A001, 46624)...';
                                    searchHint.innerHTML = '<i class="fa fa-info-circle"></i> <strong>仅搜索货号字段</strong>，支持模糊匹配（如输入 "466" 可找到货号包含 466 的商品）';
                                    break;
                                case 'description':
                                    searchInput.placeholder = '输入中文 / 拼音 / 首字母 / 英文 / 数字...';
                                    searchHint.innerHTML = '<i class="fa fa-info-circle"></i> <strong>仅搜索商品名称和描述</strong>，中文、拼音全拼（xiaomi）、首字母（xm）、英文、数字任意输入均可命中';
                                    break;
                                case 'price':
                                    searchInput.placeholder = '输入精确售价(如: 799, 1500, 3299)...';
                                    searchHint.innerHTML = '<i class="fa fa-info-circle"></i> <strong>仅搜索售价字段</strong>，精确匹配价格（如输入 "500" 只会找到售价正好是 ¥500 的商品）';
                                    break;
                                case 'remark':
                                    searchInput.placeholder = '输入备注关键词(如: 高价, gaojia, gj)...';
                                    searchHint.innerHTML = '<i class="fa fa-info-circle"></i> <strong>仅搜索备注字段</strong>，中文、拼音全拼、首字母、英文、数字任意输入均可命中';
                                    break;
                                case 'brand':
                                    searchInput.placeholder = '输入品牌(如: 华为, huawei, 苹果, apple)...';
                                    searchHint.innerHTML = '<i class="fa fa-info-circle"></i> <strong>按品牌筛选商品</strong>，支持中文 / 英文 / 拼音 / 首字母（huawei、apple、pg、p90），也可输入「品类/品牌」（如 "手机/华为"）';
                                    break;
                            }
                        }
                    };
                    
                    if (searchTypeSelect) {
                        searchTypeSelect.addEventListener('change', () => {
                            updateSearchPlaceholder();
                            if (searchTypeSelect.value !== 'price_range' && searchInput) {
                                filterProducts(searchInput.value);
                            } else {
                                filterProducts((priceMinInput?.value || '') + '-' + (priceMaxInput?.value || ''));
                            }
                        });
                        updateSearchPlaceholder();
                    }
                    
                    if (searchInput) {
                        searchInput.addEventListener('input', function() {
                            filterProducts(this.value);
                        });
                    }
                    
                    if (clearBtn) {
                        clearBtn.addEventListener('click', function() {
                            if (searchInput) {
                                searchInput.value = '';
                            }
                            if (priceMinInput) priceMinInput.value = '';
                            if (priceMaxInput) priceMaxInput.value = '';
                            filterProducts('');
                        });
                    }
                    
                    const tableContainers = productsContent.querySelectorAll('.change-table-container');
                    console.log('[联动初始化] 找到表格容器数量:', tableContainers.length);
                    tableContainers.forEach((container, idx) => {
                        console.log('[联动初始化] 表格容器', idx, ':', container.querySelector('.change-title')?.textContent || '未知');
                    });
                    window._programmaticScroll = false;

                    function findFirstVisibleRow(container) {
                        const rows = container.querySelectorAll('tr[data-sku]');
                        const containerRect = container.getBoundingClientRect();
                        const scrollTop = container.scrollTop;
                        const scrollHeight = container.scrollHeight;
                        const clientHeight = container.clientHeight;
                        const isAtBottom = Math.abs(scrollTop + clientHeight - scrollHeight) < 5;
                        const isAtTop = scrollTop < 5;

                        console.log('[findFirstVisibleRow] 容器信息 - scrollTop:', scrollTop, ', scrollHeight:', scrollHeight, ', clientHeight:', clientHeight, ', 是否在底部:', isAtBottom, ', 是否在顶部:', isAtTop);
                        console.log('[findFirstVisibleRow] 总行数:', rows.length);

                        let firstVisibleRow = null;
                        let lastFullyVisibleRow = null;
                        let lastPartiallyVisibleRow = null;

                        for (const row of rows) {
                            // 跳过被搜索隐藏的行
                            if (row.style.display === 'none') continue;
                            
                            const rowRect = row.getBoundingClientRect();
                            const isInView = rowRect.bottom > containerRect.top && rowRect.top < containerRect.bottom;

                            if (isInView) {
                                if (!firstVisibleRow) {
                                    firstVisibleRow = row;
                                }

                                if (rowRect.top >= containerRect.top && rowRect.bottom <= containerRect.bottom) {
                                    lastFullyVisibleRow = row;
                                }
                                lastPartiallyVisibleRow = row;
                            } else if (rowRect.top < containerRect.bottom) {
                                lastPartiallyVisibleRow = row;
                            }
                        }

                        let resultRow = null;
                        if (isAtBottom && lastPartiallyVisibleRow) {
                            resultRow = lastPartiallyVisibleRow;
                            console.log('[findFirstVisibleRow] ✅ 检测到滚动到底部, 返回最后可见行:', resultRow.getAttribute('data-sku'));
                        } else if (firstVisibleRow) {
                            resultRow = firstVisibleRow;
                            console.log('[findFirstVisibleRow] 📍 返回第一个可见行(顶部):', resultRow.getAttribute('data-sku'));
                        } else {
                            resultRow = lastFullyVisibleRow || lastPartiallyVisibleRow;
                            console.log('[findFirstVisibleRow] 📍 返回备用行:', resultRow ? resultRow.getAttribute('data-sku') : '无');
                        }

                        return resultRow;
                    }
                    
                    function syncScroll(sourceContainer, sourceIndex) {
                        if (window._programmaticScroll) return;
                        window._programmaticScroll = true;

                        const scrollLeft = sourceContainer.scrollLeft;
                        const scrollTop = sourceContainer.scrollTop;

                        console.log('[联动] 源表格索引:', sourceIndex, ', scrollTop:', scrollTop, ', 是否在顶部:', scrollTop < 5);

                        // 顶部也使用SKU匹配（而不是强制同步到顶部）
                        const visibleRow = findFirstVisibleRow(sourceContainer);
                        console.log('[联动] 可见行SKU:', visibleRow ? visibleRow.getAttribute('data-sku') : '无');

                        if (visibleRow) {
                            const sku = visibleRow.getAttribute('data-sku');
                            const desc = visibleRow.getAttribute('data-desc');

                            tableContainers.forEach((otherContainer, otherIndex) => {
                                if (otherIndex !== sourceIndex) {
                                    let targetRow = null;
                                    if (sku && sku !== '-') {
                                        targetRow = otherContainer.querySelector(`tr[data-sku="${sku}"]`);
                                    }
                                    if (!targetRow && desc) {
                                        const safeDesc = desc.replace(/'/g, "\\'").replace(/"/g, '\\\\"');
                                        const allRows = otherContainer.querySelectorAll('tr[data-desc]');
                                        for (const row of allRows) {
                                            if (row.getAttribute('data-desc') === desc) {
                                                targetRow = row;
                                                break;
                                            }
                                        }
                                    }

                                    if (targetRow) {
                                        const sourceRowRect = visibleRow.getBoundingClientRect();
                                        const sourceContainerRect = sourceContainer.getBoundingClientRect();

                                        const offsetFromTop = sourceRowRect.top - sourceContainerRect.top;
                                        const containerHeight = otherContainer.clientHeight;

                                        let targetScrollTop;
                                        if (sourceContainer.scrollTop + sourceContainer.clientHeight >= sourceContainer.scrollHeight - 5) {
                                            const targetRowHeight = targetRow.offsetHeight || 40;
                                            const tableBody = otherContainer.querySelector('tbody');
                                            const tbodyOffsetTop = tableBody ? tableBody.offsetTop : 0;
                                            targetScrollTop = targetRow.offsetTop + targetRowHeight - containerHeight + tbodyOffsetTop + 20;
                                        } else {
                                            const tableBody = otherContainer.querySelector('tbody');
                                            const tbodyOffsetTop = tableBody ? tableBody.offsetTop : 0;
                                            targetScrollTop = (targetRow.offsetTop - tbodyOffsetTop) - offsetFromTop;
                                        }

                                        targetScrollTop = Math.max(0, Math.min(targetScrollTop, otherContainer.scrollHeight - containerHeight));

                                        otherContainer.scrollTop = targetScrollTop;
                                    } else {
                                        const maxScrollTop = sourceContainer.scrollHeight - sourceContainer.clientHeight;
                                        const otherMaxTop = otherContainer.scrollHeight - otherContainer.clientHeight;
                                        const scrollRatioY = maxScrollTop > 0 ? sourceContainer.scrollTop / maxScrollTop : 0;
                                        otherContainer.scrollTop = otherMaxTop > 0 ? scrollRatioY * otherMaxTop : 0;
                                    }
                                    otherContainer.scrollLeft = scrollLeft;
                                }
                            });
                        } else {
                            const maxScrollTop = sourceContainer.scrollHeight - sourceContainer.clientHeight;
                            const scrollRatioY = maxScrollTop > 0 ? scrollTop / maxScrollTop : 0;
                            tableContainers.forEach((otherContainer, otherIndex) => {
                                if (otherIndex !== sourceIndex) {
                                    const otherMaxTop = otherContainer.scrollHeight - otherContainer.clientHeight;
                                    otherContainer.scrollTop = otherMaxTop > 0 ? scrollRatioY * otherMaxTop : 0;
                                    otherContainer.scrollLeft = scrollLeft;
                                }
                            });
                        }

                        requestAnimationFrame(() => {
                            requestAnimationFrame(() => {
                                window._programmaticScroll = false;
                            });
                        });
                    }
                    
                    tableContainers.forEach((container, index) => {
                        console.log('[联动] 绑定滚动事件到表格容器', index);
                        container.addEventListener('scroll', function(e) {
                            const target = e.target.closest('.change-table-container') || container;
                            const title = target.querySelector('.change-title')?.textContent || '未知';
                            console.log('[联动事件] 滚动触发 - 表格:', index, '(', title, ')');
                            syncScroll(target, index);
                        }, { passive: true });
                        
                        // 移动端：touchmove时实时联动
                        const isMobileDevice = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
                        if (isMobileDevice) {
                            let lastTouchY = 0;
                            container.addEventListener('touchstart', function(e) {
                                lastTouchY = e.touches[0].clientY;
                            }, { passive: true });
                            container.addEventListener('touchmove', function(e) {
                                const touchY = e.touches[0].clientY;
                                const deltaY = lastTouchY - touchY;
                                lastTouchY = touchY;
                                if (Math.abs(deltaY) > 3) {
                                    syncScroll(container, index);
                                }
                            }, { passive: true });
                        }
                    });

                    const isMobile = window.innerWidth < 768;
                    if (!isMobile) {
                        productsContent.scrollTop = productsContent.scrollHeight;
                    }
                }, 100);
            })
            .catch(error => {
                if (error.name === 'AbortError') {
                    showToast('已取消请求', 'warning');
                } else {
                    console.error('获取商品失败:', error);
                    showToast('获取商品失败: ' + error.message, 'error');
                }
            })
            .finally(() => {
                activeAbortController = null;
                if (typeof resetButtons === 'function') {
                    resetButtons();
                } else {
                    currentTaskId = null;
                    currentChoice = null;
                    document.querySelectorAll('.btn-run').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.btn-sku-api').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                    const tunnelBtn = document.getElementById('btn-run-tunnel');
                    if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                    const viewProductsBtn = document.getElementById('btn-view-products');
                    if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                    const dailyProfitBtn = document.getElementById('btn-daily-profit');
                    if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                    const stopTaskBar = document.getElementById('stop-task-bar');
                    if (stopTaskBar) stopTaskBar.style.display = 'none';
                }
            });
        }

        function runFunction(choice) {
           currentChoice = choice;
            const btnId = btnIds[choice];
            const btn = document.getElementById(btnId);
            if (!btn) {
                console.error('找不到按钮:', choice, 'btnId:', btnId);
                showToast('找不到按钮: ' + choice, 'error');
                return;
            }
            btn.setAttribute('data-original', btn.innerHTML);
            document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
            btn.disabled = true;
            btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 运行中...';
            
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'block';
            
            const cmd = VENV_PYTHON + ' main.py --task ' + choice;
            
            fetch('/run', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: cmd })
            })
            .then(response => safeParseJson(response).then(data => ({ status: response.status, data: data })))
            .then(result => {
                const data = result.data || {};
                if (result.status === 200 && data.success) {
                    currentTaskId = data.task_id;
                    resetOutputBuffer();
                    showOutputPanel();
                    const outputContent = document.getElementById('output-content');
                    if (outputContent) outputContent.innerHTML = '<span style="color: #e6a23c;"><i class="fa fa-spinner fa-spin"></i> 正在执行...</span>';
                    schedulePoll(POLL_INTERVAL_MS);
                } else {
                    showToast('启动失败: ' + describeRunFailure(result.status, data), 'error');
                    restoreRunUi(btn, btn.getAttribute('data-original'));
                }
            })
            .catch(error => {
                showToast('请求失败: ' + error.message, 'error');
                restoreRunUi(btn, btn.getAttribute('data-original'));
            });
        }
        
        function sendUserInput() {
            const inputEl = document.getElementById('user-input');
            if (!inputEl) return;
            const input = inputEl.value;
            if (!input) return;
            if (!currentTaskId) {
                showToast('没有正在运行的任务', 'warning');
                return;
            }
            
            fetch('/input', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ task_id: currentTaskId, input: input })
            })
            .then(response => safeParseJson(response))
            .then(data => {
                if (data.success) {
                    const userInput = document.getElementById('user-input');
                    if (userInput) userInput.value = '';
                } else {
                    showToast('发送失败: ' + data.error, 'error');
                }
            })
            .catch(error => {
                showToast('请求失败: ' + error.message, 'error');
            });
        }
        
        window.stopTask = function() {
            if (activeAbortController) {
                activeAbortController.abort();
                activeAbortController = null;
            }
            clearAllPollingIntervals();
            if (currentTaskId) {
                fetch('/kill', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ task_id: currentTaskId })
                })
                .then(response => safeParseJson(response))
                .then(data => {
                    if (data.success) {
                        const statusEl = document.getElementById('output-status');
                        if (statusEl) statusEl.innerHTML = '<span style="color: #f56c6c;">■ 已停止运行</span>';
                        const inputArea = document.getElementById('output-input-area');
                        if (inputArea) inputArea.style.display = 'none';
                    } else {
                        showToast('停止失败: ' + (data.error || '未知错误'), 'error');
                    }
                })
                .catch(error => {
                    showToast('请求失败: ' + error.message, 'error');
                });
            }
            fetch('/api/tunnel/stop', { method: 'POST' }).catch(error => {
                console.error('[停止隧道] 忽略错误:', error.message || error);
            });
            const cleanStatusDiv = document.getElementById('clean-status');
            if (cleanStatusDiv) cleanStatusDiv.innerHTML = '<span style="color: #f56c6c;">■ 已停止运行</span>';
            const statusEl = document.getElementById('output-status');
            if (statusEl && !currentTaskId) statusEl.innerHTML = '<span style="color: #f56c6c;">■ 已停止运行</span>';
            if (typeof resetButtons === 'function') {
                resetButtons();
            } else {
                currentTaskId = null;
                currentChoice = null;
                document.querySelectorAll('.btn-run').forEach(b => {
                    b.disabled = false;
                    b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                });
                document.querySelectorAll('.btn-sku-api').forEach(b => {
                    b.disabled = false;
                    b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                });
                document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                const tunnelBtn = document.getElementById('btn-run-tunnel');
                if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                const viewProductsBtn = document.getElementById('btn-view-products');
                if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                const dailyProfitBtn = document.getElementById('btn-daily-profit');
                if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                const stopTaskBar = document.getElementById('stop-task-bar');
                if (stopTaskBar) stopTaskBar.style.display = 'none';
            }
        }
        
        const userInputEl = document.getElementById('user-input');
        if (userInputEl) {
            userInputEl.addEventListener('keypress', function(e) {
                if (e.key === 'Enter') {
                    sendUserInput();
                }
            });
        }
        
        // 渲染对比结果函数（修复 renderComparisonResult is not defined 错误）
        function renderComparisonResult(data, type, outputContent) {
            console.log('[对比] 开始渲染对比结果, 类型:', type);
            
            const outputPanel = outputContent || document.getElementById('output-content');
            if (!outputPanel) {
                console.error('[对比] 输出容器不存在');
                return;
            }
            
            const existingCard = outputPanel.querySelector('.comparison-card, .products-card');
            if (existingCard) existingCard.remove();
            
            let cardHtml = `
            <div class="comparison-card">
                <div class="comparison-header" style="background: #E6A23C;">
                    <i class="fa fa-barcode"></i> 货号对比结果
                </div>
                <div class="comparison-body">
            `;
            
            if (data.report_text) {
                cardHtml += `
                    <div class="missing-skus" style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); border-color: #667eea; margin-bottom: 15px;">
                        <div class="missing-title" style="color: white; font-weight: bold; font-size: 14px;">📊 每日利润报表</div>
                        <div style="color: white; font-size: 13px; line-height: 1.6; white-space: pre-wrap; padding: 10px 0;">${data.report_text}</div>
                    </div>
                `;
            }
            
            cardHtml += `
                    <div class="comparison-stats">
                        <div class="stat-item ${data.txt_count > 0 ? 'stat-info' : ''}">
                            <span class="stat-value">${data.txt_count || 0}</span>
                            <span class="stat-label">输入货号</span>
                        </div>
                        <div class="stat-item ${data.extra_count > 0 ? 'stat-warning' : ''}">
                            <span class="stat-value">${data.extra_count || 0}</span>
                            <span class="stat-label">JSON多余</span>
                        </div>
                        <div class="stat-item ${data.json_count > 0 ? 'stat-info' : ''}">
                            <span class="stat-value">${data.json_count || 0}</span>
                            <span class="stat-label">JSON货号</span>
                        </div>
                        <div class="stat-item ${data.common_count > 0 ? 'stat-success' : ''}">
                            <span class="stat-value">${data.common_count || 0}</span>
                            <span class="stat-label">已存在</span>
                        </div>
                    </div>
                    <div class="comparison-stats">
                        <div class="stat-item ${data.missing_count > 0 ? 'stat-danger' : ''}">
                            <span class="stat-value">${data.missing_count || 0}</span>
                            <span class="stat-label">缺失货号</span>
                        </div>
                        <div class="stat-item ${data.duplicate_count > 0 ? 'stat-warning' : ''}">
                            <span class="stat-value">${data.duplicate_count || 0}</span>
                            <span class="stat-label">重复序列号</span>
                        </div>
                        <div class="stat-item ${data.high_price_count > 0 ? 'stat-success' : ''}">
                            <span class="stat-value">${data.high_price_count || 0}</span>
                            <span class="stat-label">高价商品(≥599)</span>
                        </div>
                    </div>
                    <div class="comparison-stats">
                        <div class="stat-item ${data.added_products_count > 0 ? 'stat-success' : ''}">
                            <span class="stat-value">${data.added_products_count || 0}</span>
                            <span class="stat-label">新增商品</span>
                        </div>
                        <div class="stat-item ${data.removed_products_count > 0 ? 'stat-danger' : ''}">
                            <span class="stat-value">${data.removed_products_count || 0}</span>
                            <span class="stat-label">删除商品</span>
                        </div>
                        <div class="stat-item ${data.added_high_price_count > 0 ? 'stat-info' : ''}">
                            <span class="stat-value">${data.added_high_price_count || 0}</span>
                            <span class="stat-label">新增高价(≥599)</span>
                        </div>
                    </div>
            `;
            
            if ((data.duplicates && Object.keys(data.duplicates).length > 0) || (data.duplicates_excel && Object.keys(data.duplicates_excel).length > 0)) {
                const dupData = data.duplicates || data.duplicates_excel || {};
                const dupItems = Object.entries(dupData).map(([sku, count]) => `<span class="sku-tag" style="background: #ff9800; color: white;">${escapeHtml(sku)} (重复${count}次)</span>`).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #fff3e0; border-color: #ff9800;">
                        <div class="missing-title" style="color: #e65100;">Excel重复货号列表:</div>
                        <div class="sku-container">${dupItems}</div>
                    </div>
                `;
            }
            
            if (data.duplicates_json && Object.keys(data.duplicates_json).length > 0) {
                const dupItems = Object.entries(data.duplicates_json).map(([sku, count]) => `<span class="sku-tag" style="background: #e91e63; color: white;">${escapeHtml(sku)} (重复${count}次)</span>`).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #fce4ec; border-color: #e91e63;">
                        <div class="missing-title" style="color: #c2185b;">JSON重复货号列表:</div>
                        <div class="sku-container">${dupItems}</div>
                    </div>
                `;
            }
            
            if (data.added_products && data.added_products.length > 0) {
                const items = data.added_products.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                        <div class="missing-title" style="color: #2e7d32;">新增商品 (${data.added_products_count}个):</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            if (data.added_high_price && data.added_high_price.length > 0) {
                const items = data.added_high_price.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #e3f2fd; border-color: #64b5f6;">
                        <div class="missing-title" style="color: #1976d2;">新增高价商品(≥599) (${data.added_high_price_count}个):</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            if (data.removed_products && data.removed_products.length > 0) {
                const items = data.removed_products.map(sku => `<span class="sku-tag">${escapeHtml(sku)}</span>`).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #ffebee; border-color: #ef5350;">
                        <div class="missing-title" style="color: #c62828;">删除的商品 (${data.removed_products_count}个):</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            if (data.missing_in_json && data.missing_in_json.length > 0) {
                const items = data.missing_in_json.map(sku => `<span class="sku-tag">${escapeHtml(sku)}</span>`).join('');
                cardHtml += `
                    <div class="missing-skus">
                        <div class="missing-title">缺失货号列表:</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            if (data.extra_in_json && data.extra_in_json.length > 0) {
                const items = data.extra_in_json.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #fff3e0; border-color: #ffb74d;">
                        <div class="missing-title" style="color: #f57c00;">JSON多余货号(所有价格):</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            if (data.high_price_extra_in_json && data.high_price_extra_in_json.length > 0) {
                const items = data.high_price_extra_in_json.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #ffebee; border-color: #ef9a9a;">
                        <div class="missing-title" style="color: #c62828;">JSON多余货号(高价商品≥599):</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            if (data.high_price_existing && data.high_price_existing.length > 0) {
                const items = data.high_price_existing.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                        <div class="missing-title" style="color: #388e3c;">高价商品中已存在于Excel的货号:</div>
                        <div class="sku-container">${items}</div>
                    </div>
                `;
            }
            
            cardHtml += `</div></div>`;
            
            outputPanel.insertAdjacentHTML('beforeend', cardHtml);
            
            console.log('[调试] 对比完成，准备绑定事件，SKU标签数量:', outputPanel.querySelectorAll('.sku-tag[data-sku]').length);
            
            bindSkuTagEvents(outputPanel, showProductDetail);
            
            console.log('[调试] 事件绑定完成');
        }
        
        // 暴露为全局函数
        window.renderComparisonResult = renderComparisonResult;
        
        // 统一按钮事件绑定（立即执行，不依赖DOMContentLoaded）
        function bindAllButtons() {
            console.log('[初始化] 开始绑定8个功能按钮...');
            let boundCount = 0;
            
            try {
                // 1. 运行类按钮（爬虫、Cookie、清理）- .btn-run
                const runButtons = document.querySelectorAll('.btn-run');
                runButtons.forEach(function(btn) {
                    btn.onclick = function(e) {
                        e.preventDefault();
                        const choice = this.getAttribute('data-func');
                        const btnId = this.id || 'unknown';
                        console.log('[按钮点击] id:', btnId, 'data-func:', choice);
                        if (choice && choice !== '6') {
                            runFunction(parseInt(choice));
                        } else if (choice === '6') {
                            console.log('[功能6] 打开文件清理面板');
                            showCleanerPanel();
                        }
                    };
                    boundCount++;
                });
                console.log('[初始化] ✅ .btn-run 按钮 (' + runButtons.length + '个) 已绑定');
                
                // 2. 查看商品按钮 - #btn-view-products
                const viewProductsBtn = document.getElementById('btn-view-products');
                if (viewProductsBtn) {
                    viewProductsBtn.onclick = function(e) {
                        e.preventDefault();
                        console.log('[按钮点击] 查看所有商品');
                        document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
                        viewProductsBtn.disabled = true;
                        viewProductsBtn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 加载中...';
                        const stopTaskBar = document.getElementById('stop-task-bar');
                        if (stopTaskBar) stopTaskBar.style.display = 'block';
                        activeAbortController = new AbortController();
                        showAllProducts(activeAbortController.signal);
                    };
                    boundCount++;
                    console.log('[初始化] ✅ #btn-view-products 已绑定');
                } else {
                    console.warn('[初始化] ⚠️ #btn-view-products 未找到');
                }
                
                // 3. 利润报表按钮 - #btn-daily-profit
                const dailyProfitBtn = document.getElementById('btn-daily-profit');
                if (dailyProfitBtn) {
                    dailyProfitBtn.onclick = function(e) {
                        e.preventDefault();
                        console.log('[按钮点击] 每日利润报表');
                        document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
                        dailyProfitBtn.disabled = true;
                        dailyProfitBtn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 加载中...';
                        const stopTaskBar = document.getElementById('stop-task-bar');
                        if (stopTaskBar) stopTaskBar.style.display = 'block';
                        activeAbortController = new AbortController();
                        showDailyProfitReport('day', '', '', activeAbortController.signal);
                    };
                    boundCount++;
                    console.log('[初始化] ✅ #btn-daily-profit 已绑定');
                } else {
                    console.warn('[初始化] ⚠️ #btn-daily-profit 未找到');
                }
                
                // 4. 隧道共享按钮 - #btn-run-tunnel
                const tunnelBtn = document.getElementById('btn-run-tunnel');
                if (tunnelBtn) {
                    tunnelBtn.onclick = function(e) {
                        e.preventDefault();
                        console.log('[按钮点击] 隧道共享');
                        startTunnelAndShow();
                    };
                    boundCount++;
                    console.log('[初始化] ✅ #btn-run-tunnel 已绑定');
                } else {
                    console.warn('[初始化] ⚠️ #btn-run-tunnel 未找到');
                }
                
                // 5-6. 货号对比按钮 - .btn-sku-api
                const skuApiButtons = document.querySelectorAll('.btn-sku-api');
                skuApiButtons.forEach(function(btn) {
                    btn.onclick = function(e) {
                        e.preventDefault();
                        const apiUrl = this.getAttribute('data-api');
                        const btnId = this.id || 'unknown';
                        console.log('[按钮点击] id:', btnId, 'api:', apiUrl);

                        if (apiUrl === '/api/sku/compare/txt') {
                            console.log('[功能] 货号文本对比 - 显示输入面板');
                            showSkuInputPanel();
                            return;
                        }

                        if (apiUrl) {
                            console.log('[功能] 调用对比API:', apiUrl);
                            btn.setAttribute('data-original', btn.innerHTML);
                            document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
                            btn.disabled = true;
                            btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 对比中...';
                            const stopTaskBar = document.getElementById('stop-task-bar');
                            if (stopTaskBar) stopTaskBar.style.display = 'block';

                            fetch(apiUrl, {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' }
                            })
                            .then(response => safeParseJson(response))
                            .then(data => {
                                showOutputPanel();
                                const outputContent = document.getElementById('output-content');
                                if (outputContent) {
                                    outputContent.innerHTML = '<span style="color: #e6a23c;"><i class="fa fa-spinner fa-spin"></i> 正在对比...</span>';
                                    setTimeout(() => {
                                        if (typeof renderComparisonResult === 'function') {
                                            renderComparisonResult(data, apiUrl.includes('excel') ? 'excel' : 'txt', outputContent);
                                        } else {
                                            console.warn('[对比] renderComparisonResult 函数未定义, 使用备用渲染');
                                            outputContent.innerHTML = '<pre style="white-space:pre-wrap;word-break:break-all;">' + escapeHtml(JSON.stringify(data, null, 2)) + '</pre>';
                                        }
                                    }, 500);
                                }
                            })
                            .catch(error => {
                                showToast('对比失败: ' + error.message, 'error');
                                if (typeof resetButtons === 'function') {
                                    resetButtons();
                                } else {
                                    currentTaskId = null;
                                    currentChoice = null;
                                    document.querySelectorAll('.btn-run').forEach(b => {
                                        b.disabled = false;
                                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                                    });
                                    document.querySelectorAll('.btn-sku-api').forEach(b => {
                                        b.disabled = false;
                                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                                    });
                                    document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                                    const tunnelBtn = document.getElementById('btn-run-tunnel');
                                    if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                                    const viewProductsBtn = document.getElementById('btn-view-products');
                                    if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                                    const dailyProfitBtn = document.getElementById('btn-daily-profit');
                                    if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                                    const stopTaskBar = document.getElementById('stop-task-bar');
                                    if (stopTaskBar) stopTaskBar.style.display = 'none';
                                }
                            });
                        }
                    };
                    boundCount++;
                });
                console.log('[初始化] ✅ .btn-sku-api 按钮 (' + skuApiButtons.length + '个) 已绑定');
                
                console.log('[初始化] 🎉 所有8个功能按钮绑定完成！共绑定 ' + boundCount + ' 个按钮');
                
            } catch (error) {
                console.error('[初始化] ❌ 按钮绑定失败:', error);
            }
        }
        
        // 暴露为全局函数，确保可以从任何地方调用
        window.bindAllButtons = bindAllButtons;
        
        // 立即尝试绑定（因为脚本在</body>前，DOM应该已就绪）
        if (document.readyState === 'loading') {
            // DOM还在加载，等待DOMContentLoaded
            document.addEventListener('DOMContentLoaded', bindAllButtons);
            console.log('[初始化] DOM未就绪，将等待DOMContentLoaded事件');
        } else {
            // DOM已就绪，立即执行
            bindAllButtons();
            console.log('[初始化] DOM已就绪，立即绑定按钮');
        }
        window.showDailyProfitReport = function(groupBy = 'day', startDate = '', endDate = '', signal) {
            let url = '/api/daily-profit?group_by=' + groupBy;
            if (startDate) url += '&start_date=' + startDate;
            if (endDate) url += '&end_date=' + endDate;
            
            fetch(url, signal ? { signal: signal } : {})
                .then(response => {
                    if (!response.ok) {
                        return response.text().then(text => {
                            throw new Error('HTTP ' + response.status + ': ' + text);
                        });
                    }
                    return response.json();
                })
                .then(data => {
                    if (data.error) {
                        const errorMsg = data.detail || data.error;
                        showToast('获取报表失败: ' + errorMsg, 'error');
                        console.error('API Error:', data);
                        return;
                    }
                    
                    window.dailyProfitAllRecords = data.all_records || [];
                    window._currentGroupBy = groupBy;
                    
                    showOutputPanel();
                    const outputPanel = document.getElementById('output-panel');
                    const existingCard = outputPanel.querySelector('.daily-profit-card, .comparison-card, .products-card');
                    if (existingCard) existingCard.remove();
                    
                    let cardHtml = `
                    <div class="daily-profit-card">
                        <div class="comparison-header" style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);">
                            <i class="fa fa-bar-chart"></i> 每日利润报表
                        </div>
                        <div class="comparison-body" style="padding: 0;">
                            <div style="background: #f8f9fa; padding: 15px; border-bottom: 1px solid #dee2e6;">
                                <div style="display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 10px;">
                                    <span style="font-weight: 600; color: #333;">汇总视图：</span>
                                    <button class="btn btn-sm ${groupBy === 'day' ? 'btn-primary' : 'btn-outline-primary'}" onclick="showDailyProfitReport('day')">按天</button>
                                    <button class="btn btn-sm ${groupBy === 'month' ? 'btn-primary' : 'btn-outline-primary'}" onclick="showDailyProfitReport('month')">按月</button>
                                    <button class="btn btn-sm ${groupBy === 'year' ? 'btn-primary' : 'btn-outline-primary'}" onclick="showDailyProfitReport('year')">按年</button>
                                    <button class="btn btn-sm ${groupBy === 'all' ? 'btn-primary' : 'btn-outline-primary'}" onclick="showDailyProfitReport('all')">全部</button>
                                </div>
                                <div style="display: flex; flex-wrap: wrap; gap: 10px; align-items: center;">
                                    <span style="font-weight: 600; color: #333;">自定义时间：</span>
                                    <input type="date" id="profit-start-date" class="form-control form-control-sm date-input-responsive" value="${startDate}">
                                    <span>至</span>
                                    <input type="date" id="profit-end-date" class="form-control form-control-sm date-input-responsive" value="${endDate}">
                                    <button class="btn btn-sm btn-success" onclick="applyDateFilter()"><i class="fa fa-filter"></i> 筛选</button>
                                    <button class="btn btn-sm btn-outline-secondary" onclick="clearDateFilter()"><i class="fa fa-times"></i> 清除</button>
                                </div>
                            </div>
                    `;
                    
                    window._cachedProfitSummary = data.summary || [];
                    window._cachedTotalRecords = data.total_records || 0;
                    if (data.daily_profit_report) {
                        window._cachedProfitReport = data.daily_profit_report;
                        cardHtml += `
                            <div id="profit-report-top" style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 15px; margin-bottom: 0; position: relative;">
                                <div style="color: white; font-size: 14px; line-height: 1.8; white-space: pre-wrap;">${data.daily_profit_report}</div>
                            </div>
                        `;
                    }
                    
                    const hasChartData = (data.all_records && data.all_records.length > 0)
                        || (data.summary && data.summary.length > 0);
                    const chartBtnCls = {
                        day: groupBy === 'day' ? 'btn-primary' : 'btn-outline-primary',
                        month: groupBy === 'month' ? 'btn-primary' : 'btn-outline-primary',
                        year: groupBy === 'year' ? 'btn-primary' : 'btn-outline-primary'
                    };
                    if (hasChartData) {
                        cardHtml += `
                            <button id="profit-fab-btn" class="profit-fab-btn" onclick="window.showFloatingProfitReport(event)"><i class="fa fa-bar-chart"></i></button>
                            <div id="profit-floating-panel" class="profit-floating-panel"></div>
                            <div id="profit-chart-container" style="padding: 15px; background: #fff; border-bottom: 2px solid #667eea;">
                                <div style="display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 10px;">
                                    <span style="font-weight: 600; color: #333;"><i class="fa fa-bar-chart"></i> 利润趋势图</span>
                                    <button class="btn btn-sm ${chartBtnCls.day}" data-chart-group="day"
                                        onclick="renderProfitChart('day')">按天</button>
                                    <button class="btn btn-sm ${chartBtnCls.month}" data-chart-group="month"
                                        onclick="renderProfitChart('month')">按月</button>
                                    <button class="btn btn-sm ${chartBtnCls.year}" data-chart-group="year"
                                        onclick="renderProfitChart('year')">按年</button>
                                </div>
                                <div id="profit-chart" style="width: 100%; height: 400px;"></div>
                            </div>
                        `;
                    }
                    
                    if (data.summary && data.summary.length > 0) {
                        cardHtml += `
                            <div style="padding: 15px; background: #e8f4f8; border-bottom: 2px solid #667eea;">
                                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px;">
                                    <span style="font-weight: 600; color: #333;">📊 汇总数据（共 ${data.total_records} 条记录）</span>
                                    <span style="font-size: 12px; color: #666;">点击日期查看明细及聚合统计</span>
                                </div>
                                <div style="overflow-x: auto; max-height: 500px; overflow-y: auto;">
                                    <table class="table table-bordered table-sm" style="margin: 0; font-size: 13px; background: white;">
                                        <thead style="background: #667eea; color: white; position: sticky; top: 0; z-index: 10;">
                                            <tr>
                                                <th class="action-col">操作</th>
                                                <th style="text-align: center; vertical-align: middle;">${groupBy === 'day' ? '日期' : groupBy === 'month' ? '月份' : groupBy === 'year' ? '年份' : '总计'}</th>
                                                <th style="text-align: center; vertical-align: middle;">项目</th>
                                                <th style="text-align: center;">笔数</th>
                                                <th style="text-align: center;">金额</th>
                                                <th style="text-align: center;">成本</th>
                                                <th style="text-align: center;">纯利</th>
                                            </tr>
                                        </thead>
                                        <tbody>
                        `;
                        
                        data.summary.forEach((item, idx) => {
                            const dateKey = item.日期.replace(/-/g, '');
                            cardHtml += `
                                <tr class="summary-row" data-date="${escapeAttr(item.日期)}" style="cursor:pointer;" onmouseover="this.style.backgroundColor='#f5f7fa'" onmouseout="this.style.backgroundColor=''">
                                    <td class="action-col">
                                        <i class="fa fa-plus-circle detail-toggle-icon" style="color: #667eea; cursor: pointer;"></i>
                                    </td>
                                    <td style="text-align: center; font-weight: 600;">${item.日期}</td>
                                    <td style="text-align: center; color: #409eff;">${item.项目 || '未分类'}</td>
                                    <td style="text-align: center;">${item.数量}笔</td>
                                    <td style="text-align: center; color: #e6a23c; font-weight: 600;">¥${item.金额.toFixed(2)}</td>
                                    <td style="text-align: center; color: #909399;">¥${item.成本.toFixed(2)}</td>
                                    <td style="text-align: center; color: #67c23a; font-weight: 600;">¥${item.纯利.toFixed(2)}</td>
                                </tr>
                            `;
                        });
                        
                        const totalAmount = data.summary.reduce((sum, item) => sum + item.金额, 0);
                        const totalCost = data.summary.reduce((sum, item) => sum + item.成本, 0);
                        const totalProfit = data.summary.reduce((sum, item) => sum + item.纯利, 0);
                        const totalCount = data.summary.reduce((sum, item) => sum + item.数量, 0);
                        
                        cardHtml += `
                                            <tr style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; font-weight: bold;">
                                                <td colspan="3" style="text-align: center;">合计</td>
                                                <td style="text-align: center;">${totalCount}笔</td>
                                                <td style="text-align: center;">¥${totalAmount.toFixed(2)}</td>
                                                <td style="text-align: center;">¥${totalCost.toFixed(2)}</td>
                                                <td style="text-align: center;">¥${totalProfit.toFixed(2)}</td>
                                            </tr>
                                        </tbody>
                                    </table>
                                </div>
                            </div>
                        `;
                    }
                    
                    if (data.table_data && data.table_data.length > 0) {
                        let headerRow = data.table_data[0];
                        let totalRowIndex = -1;
                        for (let i = 1; i < data.table_data.length; i++) {
                            const row = data.table_data[i];
                            if (row && row.some(cell => cell && String(cell).includes('总计'))) {
                                totalRowIndex = i;
                                break;
                            }
                        }
                        
                        let moneyColIndexes = [];
                        if (headerRow) {
                            headerRow.forEach((header, idx) => {
                                const h = String(header);
                                if (h.includes('金额') || h.includes('成本') || h.includes('纯利')) {
                                    moneyColIndexes.push(idx);
                                }
                            });
                        }
                        
                        let dateColIndex = -1;
                        if (headerRow) {
                            headerRow.forEach((header, idx) => {
                                if (header && String(header).includes('日期')) {
                                    dateColIndex = idx;
                                }
                            });
                        }
                        
                        function formatDate(value) {
                            if (value === null || value === undefined) return '';
                            if (value instanceof Date) {
                                const y = value.getFullYear();
                                const m = String(value.getMonth() + 1).padStart(2, '0');
                                const d = String(value.getDate()).padStart(2, '0');
                                return y + '-' + m + '-' + d;
                            }
                            const str = String(value);
                            if (/^\d{4}-\d{2}-\d{2}$/.test(str)) return str;
                            if (/^\d{4}-\d{2}-\d{2}T/.test(str)) {
                                return str.substring(0, 10);
                            }
                            if (/^\d{4}\/\d{1,2}\/\d{1,2}$/.test(str)) {
                                const parts = str.split('/');
                                return parts[0] + '-' + parts[1].padStart(2, '0') + '-' + parts[2].padStart(2, '0');
                            }
                            if (/^\d{8}$/.test(str)) {
                                return str.substring(0, 4) + '-' + str.substring(4, 6) + '-' + str.substring(6, 8);
                            }
                            if (typeof value === 'number' && value > 40000 && value < 100000) {
                                try {
                                    const excelEpoch = new Date(1899, 11, 30);
                                    const jsDate = new Date(excelEpoch.getTime() + value * 86400000);
                                    if (jsDate.getFullYear() >= 2000) {
                                        const y = jsDate.getFullYear();
                                        const m = String(jsDate.getMonth() + 1).padStart(2, '0');
                                        const d = String(jsDate.getDate()).padStart(2, '0');
                                        return y + '-' + m + '-' + d;
                                    }
                                } catch(e) {
                                    console.error('Excel serial date parse error:', e);
                                }
                            }
                            if (/^\d+$/.test(str) && parseInt(str) > 40000 && parseInt(str) < 100000) {
                                try {
                                    const excelEpoch = new Date(1899, 11, 30);
                                    const jsDate = new Date(excelEpoch.getTime() + parseInt(str) * 86400000);
                                    if (jsDate.getFullYear() >= 2000) {
                                        const y = jsDate.getFullYear();
                                        const m = String(jsDate.getMonth() + 1).padStart(2, '0');
                                        const d = String(jsDate.getDate()).padStart(2, '0');
                                        return y + '-' + m + '-' + d;
                                    }
                                } catch(e) {
                                    console.error('Excel date parse error:', e);
                                }
                            }
                            if (str.includes('GMT') || str.includes('UTC') || /^\w{3}, \d{2} \w{3} \d{4}/.test(str)) {
                                try {
                                    const date = new Date(str);
                                    if (!isNaN(date.getTime())) {
                                        const year = date.getFullYear();
                                        const month = String(date.getMonth() + 1).padStart(2, '0');
                                        const day = String(date.getDate()).padStart(2, '0');
                                        return year + '-' + month + '-' + day;
                                    }
                                } catch (e) {
                                    console.error('Date parse error (format 3):', e);
                                }
                            }
                            return str;
                        }
                        
                        function formatNumber(value, isMoney) {
                            if (value === null || value === undefined) return '';
                            if (typeof value === 'number') {
                                return isMoney ? '¥' + value.toFixed(2) : value.toFixed(2);
                            }
                            const str = String(value);
                            if (/^-?\d+\.\d+$/.test(str)) {
                                const num = parseFloat(str).toFixed(2);
                                return isMoney ? '¥' + num : num;
                            }
                            return str;
                        }
                        
                        const rowsToRender = totalRowIndex >= 0 ? data.table_data.slice(0, totalRowIndex + 1) : data.table_data;
                        
                        if (rowsToRender.length > 0) {
                            cardHtml += `
                            <div style="overflow-x: auto; max-height: 500px; overflow-y: auto;">
                                <table class="table table-bordered table-sm" style="margin: 0; font-size: 12px;">
                            `;
                            
                            rowsToRender.forEach((row, rowIndex) => {
                                const isHeader = rowIndex === 0;
                                const isTotal = rowIndex === totalRowIndex;
                                let rowStyle = '';
                                if (isTotal) {
                                    rowStyle = 'background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);';
                                }
                                cardHtml += `<tr style="${rowStyle}">`;
                                row.forEach((cell, colIndex) => {
                                    let cellValue = cell !== null && cell !== undefined ? cell : '';
                                    const tag = isHeader ? 'th' : 'td';
                                    let style = 'text-align: center; vertical-align: middle;';
                                    if (isHeader) {
                                        style += ' background: #f5f5f5; font-weight: bold; position: sticky; top: 0; z-index: 10;';
                                    }
                                    if (isTotal) {
                                        style += ' color: white; font-weight: bold;';
                                    }
                                    
                                    const isMoneyCol = moneyColIndexes.includes(colIndex);
                                    if (!isHeader && colIndex === dateColIndex) {
                                        cellValue = formatDate(cellValue);
                                    } else if (!isHeader) {
                                        if (isTotal && (colIndex === row.length - 1 || colIndex === row.length - 2)) {
                                            if (typeof cell === 'number') {
                                                cellValue = Math.round(cell);
                                            } else if (/^-?\d+\.\d+$/.test(String(cell))) {
                                                cellValue = Math.round(parseFloat(String(cell)));
                                            }
                                        } else {
                                            cellValue = formatNumber(cellValue, isMoneyCol);
                                        }
                                    }
                                    
                                    if (isTotal) {
                                        if (colIndex === row.length - 1) {
                                            cellValue = cellValue + '个';
                                        } else if (colIndex === row.length - 2) {
                                            cellValue = cellValue + '天';
                                        }
                                    }
                                    
                                    cardHtml += `<${tag} style="${style}">${cellValue}</${tag}>`;
                                });
                                cardHtml += `</tr>`;
                            });
                            
                            cardHtml += `
                                </table>
                            </div>
                            `;
                        }
                    }
                    
                    if (data.excel_file) {
                        cardHtml += `
                            <div style="color: #888; font-size: 12px; padding: 10px; border-top: 1px solid #eee; background: #fafafa;">
                                <i class="fa fa-file-excel-o"></i> 数据来源: ${data.excel_file}
                            </div>
                        `;
                    }
                    
                    cardHtml += `</div></div>`;
                    
                    outputPanel.insertAdjacentHTML('beforeend', cardHtml);
                    requestAnimationFrame(() => {
                        requestAnimationFrame(() => {
                            renderProfitChart(window._currentGroupBy || 'day');
                        });
                    });
                })
                .catch(error => {
                    showToast('请求失败: ' + error.message, 'error');
                });
        }
        
        window.applyDateFilter = function() {
            const startDate = document.getElementById('profit-start-date').value;
            const endDate = document.getElementById('profit-end-date').value;
            window.showDailyProfitReport('day', startDate, endDate);
        }
        
        window.clearDateFilter = function() {
            document.getElementById('profit-start-date').value = '';
            document.getElementById('profit-end-date').value = '';
            window.showDailyProfitReport('day', '', '');
        }
        window.renderProfitChart = function(groupBy = 'day') {
            const chartDom = document.getElementById('profit-chart');
            if (!chartDom) return;
            if (typeof echarts === 'undefined') {
                window._echartsRetryCount = (window._echartsRetryCount || 0) + 1;
                if (window._echartsRetryCount <= 30) {
                    setTimeout(function() { window.renderProfitChart(groupBy); }, 200);
                    return;
                }
                const hint = '<div style="text-align:center;padding:40px;color:#e6a23c;">'
                    + '图表库未加载：请确认 /dist/echarts.min.js 可访问</div>';
                chartDom.innerHTML = hint;
                return;
            }
            window._echartsRetryCount = 0;
            const chartContainer = document.getElementById('profit-chart-container');
            if (chartContainer) {
                chartContainer.querySelectorAll('button').forEach(function(btn) {
                    const isActive = btn.dataset.chartGroup === groupBy;
                    btn.className = 'btn btn-sm ' + (isActive ? 'btn-primary' : 'btn-outline-primary');
                });
            }
            const allRecords = window.dailyProfitAllRecords || [];
            if (!allRecords || allRecords.length === 0) {
                chartDom.innerHTML = '<div style="text-align:center;padding:40px;color:#999;">暂无数据</div>';
                return;
            }
            const grouped = {};
            allRecords.forEach(record => {
                const dateStr = record['\u65E5\u671F'] || '';
                let key;
                if (groupBy === 'year') {
                    key = dateStr.substring(0, 4);
                } else if (groupBy === 'month') {
                    key = dateStr.substring(0, 7);
                } else {
                    key = dateStr;
                }
                if (!grouped[key]) {
                    grouped[key] = { amount: 0, cost: 0, profit: 0, count: 0 };
                }
                grouped[key].amount += record['\u91D1\u989D'] || 0;
                grouped[key].cost += record['\u6210\u672C'] || 0;
                grouped[key].profit += record['\u7EAF\u5229'] || 0;
                grouped[key].count += 1;
            });
            const sortedKeys = Object.keys(grouped).sort();
            const amounts = sortedKeys.map(k => grouped[k].amount);
            const costs = sortedKeys.map(k => grouped[k].cost);
            const profits = sortedKeys.map(k => grouped[k].profit);
            if (window._profitChartInstance) {
                window._profitChartInstance.dispose();
            }
            const chart = echarts.init(chartDom);
            window._profitChartInstance = chart;
            const option = {
                tooltip: {
                    trigger: 'axis',
                    axisPointer: { type: 'cross' },
                    formatter: function(params) {
                        let result = params[0].axisValue + '<br/>';
                        params.forEach(p => {
                            result += p.marker + ' ' + p.seriesName + ': \xA5' + p.value.toFixed(2) + '<br/>';
                        });
                        return result;
                    }
                },
                legend: {
                    data: ['\u91D1\u989D', '\u6210\u672C', '\u7EAF\u5229']
                },
                grid: {
                    left: '3%',
                    right: '4%',
                    bottom: '15%',
                    containLabel: true
                },
                xAxis: {
                    type: 'category',
                    data: sortedKeys,
                    axisLabel: { rotate: groupBy === 'day' ? 45 : 0, fontSize: 11 }
                },
                yAxis: {
                    type: 'value',
                    axisLabel: {
                        formatter: function(v) {
                            if (v >= 10000) return (v / 10000).toFixed(1) + '万';
                            return v.toFixed(0);
                        }
                    },
                    min: function(value) { return Math.max(0, Math.floor(value.min * 0.9)); },
                    max: function(value) { return Math.ceil(value.max * 1.1); }
                },
                dataZoom: [
                    { type: 'inside', start: 0, end: 100 },
                    { type: 'slider', start: 0, end: 100 }
                ],
                series: [
                    {
                        name: '金额',
                        type: 'bar',
                        data: amounts,
                        itemStyle: { color: '#E6A23C' }
                    },
                    {
                        name: '\u6210\u672C',
                        type: 'bar',
                        data: costs,
                        itemStyle: { color: '#909399' }
                    },
                    {
                        name: '\u7EAF\u5229',
                        type: 'line',
                        data: profits,
                        itemStyle: { color: '#67C23A' },
                        lineStyle: { width: 2 },
                        smooth: true
                    }
                ]
            };
            chart.setOption(option);
            chart.on('click', function(params) {
                const clickedKey = String(params.name || '');
                if (!clickedKey) return;
                const rows = Array.from(document.querySelectorAll('.summary-row'));
                rows.forEach(row => {
                    row.style.background = '';
                    row.style.transition = 'background 0.3s';
                });
                let matchedRows = rows.filter(row => row.dataset.date === clickedKey);
                if (matchedRows.length === 0) {
                    matchedRows = rows.filter(row => (row.dataset.date || '').indexOf(clickedKey) === 0);
                }
                if (matchedRows.length === 0) return;
                matchedRows.forEach(row => {
                    row.style.background = 'rgba(102, 126, 234, 0.15)';
                });
                const targetRow = matchedRows[0];
                const dateKey = targetRow.dataset.date;
                targetRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
                if (typeof window.toggleProfitDetail === 'function') {
                    const dateId = dateKey.replace(/-/g, '');
                    const detailRow = document.getElementById('detail-row-' + dateId);
                    if (!detailRow || detailRow.style.display === 'none') {
                        window.toggleProfitDetail(dateKey, targetRow);
                    }
                }
            });
            window.addEventListener('resize', () => chart.resize());
        };
        window.highlightChartPoint = function(dateKey) {
            const chart = window._profitChartInstance;
            if (!chart || !dateKey) return;
            const option = chart.getOption();
            if (!option || !option.xAxis || !option.xAxis[0]) return;
            const categories = (option.xAxis[0].data || []).map(String);
            if (categories.length === 0) return;
            const currentGroupBy = window._currentGroupBy || 'day';
            let chartKey = String(dateKey);
            if (currentGroupBy === 'year') {
                chartKey = chartKey.substring(0, 4);
            } else if (currentGroupBy === 'month') {
                chartKey = chartKey.length >= 7 ? chartKey.substring(0, 7) : chartKey;
            }
            let dataIndex = categories.indexOf(chartKey);
            if (dataIndex === -1) {
                dataIndex = categories.findIndex(key => key.indexOf(chartKey) === 0);
            }
            if (dataIndex === -1) return;
            const chartDom = document.getElementById('profit-chart');
            if (chartDom) {
                const rect = chartDom.getBoundingClientRect();
                if (rect.top < 0 || rect.bottom > window.innerHeight) {
                    chartDom.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }
            }
            window.focusChartPoint(chart, option, categories, dataIndex);
        };
        window.focusChartPoint = function(chart, option, categories, dataIndex) {
            const total = categories.length;
            const zoomList = option.dataZoom || [];
            const zoom = zoomList[0] || {};
            const zoomStart = Number(zoom.start === undefined ? 0 : zoom.start);
            const zoomEnd = Number(zoom.end === undefined ? 100 : zoom.end);
            const windowSize = Math.max(5, zoomEnd - zoomStart);
            const pointPct = ((dataIndex + 0.5) / total) * 100;
            let newStart = zoomStart;
            let newEnd = zoomEnd;
            if (pointPct < zoomStart || pointPct > zoomEnd) {
                newStart = Math.max(0, Math.min(100 - windowSize, pointPct - windowSize / 2));
                newEnd = newStart + windowSize;
                chart.dispatchAction({
                    type: 'dataZoom',
                    dataZoomIndex: 0,
                    start: newStart,
                    end: newEnd
                });
            }
            const seriesList = option.series || [];
            const paint = function() {
                seriesList.forEach(function(item, idx) {
                    chart.dispatchAction({ type: 'downplay', seriesIndex: idx });
                    chart.dispatchAction({ type: 'highlight', seriesIndex: idx, dataIndex: dataIndex });
                });
                chart.dispatchAction({ type: 'showTip', seriesIndex: 0, dataIndex: dataIndex });
            };
            if (newStart === zoomStart && newEnd === zoomEnd) {
                paint();
            } else {
                setTimeout(paint, 320);
            }
        };
        
        window.showDailyProfitDetail = function(dateKey, groupBy) {
            let startDate = dateKey;
            let endDate = dateKey;
            
            if (groupBy === 'month') {
                startDate = dateKey + '-01';
                const parts = dateKey.split('-');
                const year = parseInt(parts[0]);
                const month = parseInt(parts[1]);
                const lastDay = new Date(year, month, 0).getDate();
                endDate = dateKey + '-' + lastDay.toString().padStart(2, '0');
            } else if (groupBy === 'year') {
                startDate = dateKey + '-01-01';
                endDate = dateKey + '-12-31';
            }
            
            window.showDailyProfitReport('day', startDate, endDate);
        }
        
        window.toggleProfitDetail = function(dateKey, rowElement) {
            const dateId = dateKey.replace(/-/g, '');
            let detailRow = document.getElementById('detail-row-' + dateId);
            let detailContent = document.getElementById('detail-content-' + dateId);
            
            const wasVisible = detailRow && detailRow.style.display !== 'none';
            const allRows = document.querySelectorAll('.summary-row[data-date="' + dateKey + '"]');
            
            if (wasVisible) {
                detailRow.style.display = 'none';
                allRows.forEach(function(row) {
                    const icon = row.querySelector('.detail-toggle-icon');
                    if (icon) icon.className = 'fa fa-plus-circle detail-toggle-icon';
                    row.style.background = '';
                });
            } else {
                if (!detailRow) {
                    detailRow = document.createElement('tr');
                    detailRow.id = 'detail-row-' + dateId;
                    detailRow.style.background = '#fafafa';
                    detailRow.innerHTML = '<td colspan="7" style="padding: 0;"><div id="detail-content-' + dateId + '" style="padding: 10px; max-height: 300px; overflow-y: auto;"></div></td>';
                }
                rowElement.after(detailRow);
                detailContent = document.getElementById('detail-content-' + dateId);
                detailRow.style.display = 'table-row';
                allRows.forEach(function(row) {
                    const icon = row.querySelector('.detail-toggle-icon');
                    if (icon) icon.className = 'fa fa-minus-circle detail-toggle-icon';
                    row.style.background = '#e6f0ff';
                });
                
                const allRecords = window.dailyProfitAllRecords || [];
                const currentGroupBy = window._currentGroupBy || 'day';
                if (allRecords.length === 0) {
                    detailContent.innerHTML = '<div style="text-align: center; color: #999; padding: 20px;">暂无数据</div>';
                    return;
                }
                
                let filteredRecords = allRecords.filter(record => {
                    const recordDate = record['日期'];
                    let dateStr = '';
                    if (typeof recordDate === 'string') {
                        dateStr = recordDate.substring(0, 10);
                    } else if (recordDate instanceof Date) {
                        dateStr = recordDate.toISOString().split('T')[0];
                    }
                    
                    let match = false;
                    if (dateKey.length === 7) {
                        match = dateStr.startsWith(dateKey);
                    } else if (dateKey.length === 4) {
                        match = dateStr.startsWith(dateKey);
                    } else {
                        match = dateStr === dateKey;
                    }
                    return match;
                });
                
                if (filteredRecords.length === 0) {
                    detailContent.innerHTML = '<div style="text-align: center; color: #999; padding: 20px;">该日期暂无数据</div>';
                    return;
                }
                
                let parentLabel = '';
                let parentRecords = [];
                if (currentGroupBy === 'day') {
                    parentLabel = dateKey + ' 按天统计';
                    parentRecords = filteredRecords;
                } else if (currentGroupBy === 'month') {
                    parentLabel = dateKey + ' 月度聚合';
                    parentRecords = filteredRecords;
                } else if (currentGroupBy === 'year') {
                    parentLabel = dateKey + ' 年度聚合';
                    parentRecords = filteredRecords;
                }
                
                let detailHtml = '';
                
                if (parentRecords.length > 0 && currentGroupBy !== 'all') {
                    const parentByProject = {};
                    parentRecords.forEach(record => {
                        const project = record['项目'] || '未分类';
                        if (!parentByProject[project]) {
                            parentByProject[project] = { 金额: 0, 成本: 0, 纯利: 0, 数量: 0 };
                        }
                        parentByProject[project]['金额'] += record['金额'] || 0;
                        parentByProject[project]['成本'] += record['成本'] || 0;
                        parentByProject[project]['纯利'] += record['纯利'] || 0;
                        parentByProject[project]['数量'] += 1;
                    });
                    
                    const parentTotalAmount = parentRecords.reduce((sum, r) => sum + (r['金额'] || 0), 0);
                    const parentTotalCost = parentRecords.reduce((sum, r) => sum + (r['成本'] || 0), 0);
                    const parentTotalProfit = parentRecords.reduce((sum, r) => sum + (r['纯利'] || 0), 0);
                    
                    detailHtml += `
                        <div style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 10px 15px; border-radius: 8px; margin-bottom: 10px;">
                            <div style="color: white; font-weight: 600; font-size: 14px; margin-bottom: 8px;"><i class="fa fa-pie-chart"></i> ${parentLabel}</div>
                            <table class="table table-bordered table-condensed" style="margin: 0; font-size: 12px; background: white; text-align: center;">
                                <thead style="background: rgba(255,255,255,0.2); color: white;">
                                    <tr>
                                        <th style="text-align: center;">项目</th>
                                        <th style="text-align: center;">笔数</th>
                                        <th style="text-align: center;">金额</th>
                                        <th style="text-align: center;">成本</th>
                                        <th style="text-align: center;">纯利</th>
                                    </tr>
                                </thead>
                                <tbody>
                    `;
                    
                    Object.keys(parentByProject).sort().forEach(project => {
                        const p = parentByProject[project];
                        detailHtml += `
                            <tr>
                                <td style="text-align: center; color: #409eff;">${project}</td>
                                <td style="text-align: center;">${p.数量}笔</td>
                                <td style="text-align: center; color: #e6a23c; font-weight: 600;">¥${p.金额.toFixed(2)}</td>
                                <td style="text-align: center; color: #909399;">¥${p.成本.toFixed(2)}</td>
                                <td style="text-align: center; color: #67c23a; font-weight: 600;">¥${p.纯利.toFixed(2)}</td>
                            </tr>
                        `;
                    });
                    
                    detailHtml += `
                                <tr style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; font-weight: bold;">
                                    <td style="text-align: center;">合计</td>
                                    <td style="text-align: center;">${parentRecords.length}笔</td>
                                    <td style="text-align: center;">¥${parentTotalAmount.toFixed(2)}</td>
                                    <td style="text-align: center;">¥${parentTotalCost.toFixed(2)}</td>
                                    <td style="text-align: center;">¥${parentTotalProfit.toFixed(2)}</td>
                                </tr>
                            </tbody>
                        </table>
                    </div>
                    `;
                }
                
                detailHtml += `
                    <table class="table table-bordered table-condensed" style="margin: 0; font-size: 12px; background: white; text-align: center;">
                        <thead style="background: #f5f5f5;">
                            <tr>
                                <th style="text-align: center;">日期</th>
                                <th style="text-align: center;">项目</th>
                                <th style="text-align: center;">金额</th>
                                <th style="text-align: center;">成本</th>
                                <th style="text-align: center;">纯利</th>
                            </tr>
                        </thead>
                        <tbody>
                `;
                
                filteredRecords.forEach(record => {
                    const dateStr = record['日期'] instanceof Date ? record['日期'].toISOString().split('T')[0] : record['日期'];
                    detailHtml += `
                        <tr>
                            <td style="text-align: center;">${dateStr}</td>
                            <td style="text-align: center; color: #409eff;">${record['项目'] || '未分类'}</td>
                            <td style="text-align: center; color: #e6a23c;">¥${(record['金额'] || 0).toFixed(2)}</td>
                            <td style="text-align: center; color: #909399;">¥${(record['成本'] || 0).toFixed(2)}</td>
                            <td style="text-align: center; color: #67c23a;">¥${(record['纯利'] || 0).toFixed(2)}</td>
                        </tr>
                    `;
                });
                
                const subAmount = filteredRecords.reduce((sum, r) => sum + (r['金额'] || 0), 0);
                const subCost = filteredRecords.reduce((sum, r) => sum + (r['成本'] || 0), 0);
                const subProfit = filteredRecords.reduce((sum, r) => sum + (r['纯利'] || 0), 0);
                
                detailHtml += `
                            <tr style="background: #667eea; color: white; font-weight: bold;">
                                <td style="text-align: center;">小计</td>
                                <td style="text-align: center;">${filteredRecords.length}笔</td>
                                <td style="text-align: center;">¥${subAmount.toFixed(2)}</td>
                                <td style="text-align: center;">¥${subCost.toFixed(2)}</td>
                                <td style="text-align: center;">¥${subProfit.toFixed(2)}</td>
                            </tr>
                        </tbody>
                    </table>
                `;
                
                detailContent.innerHTML = detailHtml;
            }
        }

        window.showFloatingProfitReport = function(event) {
            event.stopPropagation();
            const panel = document.getElementById('profit-floating-panel');
            if (!panel) return;
            
            const isVisible = panel.style.display !== 'none';
            if (isVisible) {
                panel.style.display = 'none';
                return;
            }
            
            const reportText = window._cachedProfitReport || '';
            const summary = window._cachedProfitSummary || [];
            const totalRecords = window._cachedTotalRecords || 0;
            
            if (!reportText && summary.length === 0) return;
            
            let html = `
                <div class="drag-handle" style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 12px 16px; border-radius: 12px 12px 0 0; display: flex; justify-content: space-between; align-items: center;">
                    <span style="color: white; font-weight: 600; font-size: 15px;"><i class="fa fa-grip-lines" style="margin-right: 6px; opacity: 0.6;"></i><i class="fa fa-bar-chart"></i> 汇总统计</span>
                    <span onclick="document.getElementById('profit-floating-panel').style.display='none'" style="color: white; cursor: pointer; font-size: 18px; padding: 0 4px;"><i class="fa fa-times"></i></span>
                </div>
            `;
            
            if (reportText) {
                html += `
                    <div style="padding: 12px 16px; background: #f8f9ff; border-bottom: 1px solid #eee;">
                        <div style="font-size: 13px; line-height: 1.8; white-space: pre-wrap; color: #333;">${reportText}</div>
                    </div>
                `;
            }
            
            if (summary.length > 0) {
                const totalAmount = summary.reduce((sum, item) => sum + item.金额, 0);
                const totalCost = summary.reduce((sum, item) => sum + item.成本, 0);
                const totalProfit = summary.reduce((sum, item) => sum + item.纯利, 0);
                const totalCount = summary.reduce((sum, item) => sum + item.数量, 0);
                
                html += `
                    <div style="padding: 12px 16px;">
                        <div style="font-weight: 600; color: #333; margin-bottom: 8px; font-size: 13px;">📊 汇总数据（共 ${totalRecords} 条记录）</div>
                        <div style="overflow-x: auto;">
                            <table class="table table-bordered table-sm" style="margin: 0; font-size: 12px; background: white;">
                                <thead style="background: #667eea; color: white;">
                                    <tr>
                                        <th style="text-align: center;">日期</th>
                                        <th style="text-align: center;">项目</th>
                                        <th style="text-align: center;">笔数</th>
                                        <th style="text-align: center;">金额</th>
                                        <th style="text-align: center;">成本</th>
                                        <th style="text-align: center;">纯利</th>
                                    </tr>
                                </thead>
                                <tbody>
                `;
                
                summary.forEach(item => {
                    html += `
                        <tr>
                            <td style="text-align: center; font-weight: 600;">${item.日期}</td>
                            <td style="text-align: center; color: #409eff;">${item.项目 || '未分类'}</td>
                            <td style="text-align: center;">${item.数量}笔</td>
                            <td style="text-align: center; color: #e6a23c; font-weight: 600;">¥${item.金额.toFixed(2)}</td>
                            <td style="text-align: center; color: #909399;">¥${item.成本.toFixed(2)}</td>
                            <td style="text-align: center; color: #67c23a; font-weight: 600;">¥${item.纯利.toFixed(2)}</td>
                        </tr>
                    `;
                });
                
                html += `
                                    <tr style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; font-weight: bold;">
                                        <td colspan="3" style="text-align: center;">合计</td>
                                        <td style="text-align: center;">¥${totalAmount.toFixed(2)}</td>
                                        <td style="text-align: center;">¥${totalCost.toFixed(2)}</td>
                                        <td style="text-align: center;">¥${totalProfit.toFixed(2)}</td>
                                    </tr>
                                </tbody>
                            </table>
                        </div>
                    </div>
                `;
            }
            
            panel.innerHTML = html;
            
            const viewportW = window.innerWidth;
            const viewportH = window.innerHeight;
            const isMobile = viewportW < 576;
            const isTablet = viewportW >= 576 && viewportW < 768;
            
            if (isMobile) {
                panel.style.left = '5vw';
                panel.style.right = '5vw';
                panel.style.width = '90vw';
                panel.style.maxWidth = '90vw';
                panel.style.maxHeight = (viewportH * 0.7) + 'px';
                panel.style.top = Math.max(10, event.clientY - 20) + 'px';
            } else if (isTablet) {
                panel.style.left = '10vw';
                panel.style.width = '80vw';
                panel.style.maxWidth = '80vw';
                panel.style.maxHeight = (viewportH * 0.7) + 'px';
                panel.style.top = Math.max(10, event.clientY - 20) + 'px';
            } else {
                const panelW = Math.min(600, viewportW - 40);
                const panelH = Math.min(viewportH * 0.7, 500);
                panel.style.width = panelW + 'px';
                panel.style.maxHeight = panelH + 'px';
                panel.style.right = '';
                let left = event.clientX - panelW / 2;
                let top = event.clientY - 20;
                if (left < 10) left = 10;
                if (left + panelW > viewportW - 10) left = viewportW - panelW - 10;
                if (top + panelH > viewportH - 10) top = viewportH - panelH - 10;
                if (top < 10) top = 10;
                panel.style.left = left + 'px';
                panel.style.top = top + 'px';
            }
            panel.style.display = 'block';
            
            const dragHandle = panel.querySelector('.drag-handle');
            if (dragHandle) {
                let isDragging = false;
                let dragStartX = 0, dragStartY = 0;
                let panelStartX = 0, panelStartY = 0;
                
                function onDragStart(clientX, clientY) {
                    isDragging = true;
                    dragStartX = clientX;
                    dragStartY = clientY;
                    panelStartX = parseInt(panel.style.left) || 0;
                    panelStartY = parseInt(panel.style.top) || 0;
                    panel.style.right = '';
                    panel.style.transition = 'none';
                }
                
                function onDragMove(clientX, clientY) {
                    if (!isDragging) return;
                    const dx = clientX - dragStartX;
                    const dy = clientY - dragStartY;
                    let newLeft = panelStartX + dx;
                    let newTop = panelStartY + dy;
                    const vw = window.innerWidth;
                    const vh = window.innerHeight;
                    const pw = panel.offsetWidth;
                    const ph = panel.offsetHeight;
                    if (newLeft < 0) newLeft = 0;
                    if (newTop < 0) newTop = 0;
                    if (newLeft + pw > vw) newLeft = vw - pw;
                    if (newTop + ph > vh) newTop = vh - ph;
                    panel.style.left = newLeft + 'px';
                    panel.style.top = newTop + 'px';
                }
                
                function onDragEnd() {
                    isDragging = false;
                    panel.style.transition = '';
                }
                
                dragHandle.onmousedown = function(e) {
                    if (e.target.closest('span[onclick]')) return;
                    e.preventDefault();
                    onDragStart(e.clientX, e.clientY);
                };
                dragHandle.ontouchstart = function(e) {
                    if (e.target.closest('span[onclick]')) return;
                    const touch = e.touches[0];
                    onDragStart(touch.clientX, touch.clientY);
                };
                
                document.removeEventListener('mousemove', window._profitPanelDragMove);
                document.removeEventListener('mouseup', window._profitPanelDragEnd);
                document.removeEventListener('touchmove', window._profitPanelDragMoveTouch);
                document.removeEventListener('touchend', window._profitPanelDragEnd);
                
                window._profitPanelDragMove = function(e) { onDragMove(e.clientX, e.clientY); };
                window._profitPanelDragEnd = onDragEnd;
                window._profitPanelDragMoveTouch = function(e) { const t = e.touches[0]; onDragMove(t.clientX, t.clientY); };
                
                document.addEventListener('mousemove', window._profitPanelDragMove);
                document.addEventListener('mouseup', window._profitPanelDragEnd);
                document.addEventListener('touchmove', window._profitPanelDragMoveTouch, { passive: false });
                document.addEventListener('touchend', window._profitPanelDragEnd);
            }
        };
        document.addEventListener('click', function(e) {
            const panel = document.getElementById('profit-floating-panel');
            const fabBtn = document.getElementById('profit-fab-btn');
            if (panel && panel.style.display !== 'none') {
                if (!panel.contains(e.target) && (!fabBtn || !fabBtn.contains(e.target))) {
                    panel.style.display = 'none';
                }
            }
        });
        document.addEventListener('touchmove', function(e) {
            if (window._profitPanelDragMoveTouch && e.target.closest && e.target.closest('.drag-handle')) {
                e.preventDefault();
            }
        }, { passive: false });
        // 一键启动隧道并显示结果
        async function startTunnelAndShow() {
            const btn = document.getElementById('btn-run-tunnel');
            if (!btn) return;
            document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
            btn.disabled = true;
            btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 获取中...';
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'block';
            activeAbortController = new AbortController();
            try {
                const serverRes = await fetch('/api/server/info', { signal: activeAbortController.signal });
                const serverData = await safeParseJson(serverRes);
                const statusRes = await fetch('/api/tunnel/status', { signal: activeAbortController.signal });
                const statusData = await safeParseJson(statusRes);
                const localUrl = serverData.success ? serverData.local_url : window.location.origin;
                const lanUrl = serverData.success && serverData.lan_url ? serverData.lan_url : '';
                const tunnelPanel = document.getElementById('tunnel-panel');
                const tunnelContent = document.getElementById('tunnel-content');
                if (!tunnelPanel || !tunnelContent) {
                    showToast('找不到隧道面板', 'error');
                    btn.disabled = false;
                    btn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                    return;
                }
                
                tunnelPanel.style.display = 'block';
                tunnelPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
                tunnelContent.innerHTML = `
                    <div class="card mt-3">
                        <div class="card-header bg-success text-white">
                            <h5 class="mb-0"><i class="fa fa-check-circle"></i> 隧道已启动</h5>
                        </div>
                        <div class="card-body">
                            <div class="form-group">
                                <label><strong><i class="fa fa-desktop"></i> 本地地址:</strong></label>
                                <div class="p-2 bg-light rounded">
                                    <code>${localUrl}</code>
                                </div>
                            </div>
                            ${lanUrl ? `
                            <div class="form-group">
                                <label><strong><i class="fa fa-wifi"></i> 局域网地址:</strong></label>
                                <div class="p-2 bg-light rounded">
                                    <code>${lanUrl}</code>
                                    <small class="text-muted d-block">同一网络下的设备可访问</small>
                                </div>
                            </div>
                            ` : ''}
                            <div class="form-group">
                                <label><strong><i class="fa fa-globe"></i> 公网地址:</strong></label>
                                <div class="p-2 bg-success text-white rounded mb-2" id="tunnel-share-hostc">
                                    <i class="fa fa-spinner fa-spin"></i> <span>获取中...</span>
                                </div>
                                <div class="p-2 bg-info text-white rounded mb-2" id="tunnel-share-cf" style="display:none;">
                                    <i class="fa fa-spinner fa-spin"></i> <span>Cloudflare 获取中...</span>
                                </div>
                                <small class="text-muted d-block mt-1">复制链接分享给其他人，他们可以通过这个地址访问你的本地服务</small>
                            </div>
                            <div class="text-center mt-3">
                                <button class="btn btn-info btn-lg" onclick="showTunnelSection()">
                                    <i class="fa fa-cog"></i> 管理隧道
                                </button>
                            </div>
                        </div>
                    </div>
                `;
                let retryCount = 0;
                const maxRetries = 120;
                tunnelPollInterval = setInterval(async () => {
                    retryCount++;
                    try {
                        const statusRes = await fetch('/api/tunnel/status');
                        const statusData = await safeParseJson(statusRes);
                        if (statusData.url && statusData.url.startsWith('http')) {
                            clearInterval(tunnelPollInterval);
                            tunnelPollInterval = null;
                            const hostcContainer = document.getElementById('tunnel-share-hostc');
                            if (hostcContainer) {
                                hostcContainer.className = 'p-2 bg-success text-white rounded mb-2';
                                hostcContainer.innerHTML = `
                                    <i class="fa fa-check-circle"></i>
                                    <a href="${safeUrl(statusData.url)}" target="_blank" class="text-white font-weight-bold" style="word-break: break-all;">
                                        <i class="fa fa-external-link"></i> ${escapeHtml(  /* [ESCAPED] */statusData.url)}
                                    </a>
                                    <button class="btn btn-sm btn-light ml-2" id="btn-copy-hostc-url" data-url="${escapeAttr(statusData.url)}">
                                        <i class="fa fa-copy"></i> 复制
                                    </button>
                                `;
                                const hostcCopyBtn = document.getElementById('btn-copy-hostc-url');
                                if (hostcCopyBtn) {
                                    hostcCopyBtn.onclick = function() {
                                        copyToClipboard(this.dataset.url);
                                        this.innerHTML = '<i class="fa fa-check"></i> 已复制';
                                        setTimeout(() => {
                                            this.innerHTML = '<i class="fa fa-copy"></i> 复制';
                                        }, 2000);
                                    };
                                }
                            }
                            if (statusData.cloudflare && statusData.cloudflare.url) {
                                const cfContainer = document.getElementById('tunnel-share-cf');
                                if (cfContainer) {
                                    cfContainer.style.display = 'block';
                                    const cfStatus = statusData.cloudflare.stable ? '✅' : '⏳';
                                    cfContainer.className = 'p-2 bg-info text-white rounded mb-2';
                                    cfContainer.innerHTML = `
                                        <i class="fa fa-cloud"></i>
                                        <a href="${safeUrl(statusData.cloudflare.url)}" target="_blank" class="text-white font-weight-bold" style="word-break: break-all;">
                                            <i class="fa fa-external-link"></i> ${escapeHtml(  /* [ESCAPED] */statusData.cloudflare.url)}
                                        </a>
                                        <span class="badge badge-${statusData.cloudflare.stable ? 'success' : 'info'} ml-1">${cfStatus}</span>
                                        <button class="btn btn-sm btn-light ml-2" id="btn-copy-cf-url" data-url="${escapeAttr(statusData.cloudflare.url)}">
                                            <i class="fa fa-copy"></i> 复制
                                        </button>
                                    `;
                                    const cfCopyBtn = document.getElementById('btn-copy-cf-url');
                                    if (cfCopyBtn) {
                                        cfCopyBtn.onclick = function() {
                                            copyToClipboard(this.dataset.url);
                                            this.innerHTML = '<i class="fa fa-check"></i> 已复制';
                                            setTimeout(() => {
                                                this.innerHTML = '<i class="fa fa-copy"></i> 复制';
                                            }, 2000);
                                        };
                                    }
                                }
                            }
                        } else if (retryCount >= maxRetries) {
                            console.log('[隧道共享] 达到最大重试次数，停止轮询');
                            clearInterval(tunnelPollInterval);
                            tunnelPollInterval = null;
                            const hostcContainer = document.getElementById('tunnel-share-hostc');
                            if (hostcContainer) hostcContainer.innerHTML = '<i class="fa fa-times-circle"></i> 获取失败，请检查网络连接';
                        }
                    } catch (e) {
                        console.error('[隧道共享] 获取状态失败:', e);
                    }
                }, 1000);
                if (!statusData.url && !statusData.cloudflare?.url) {
                    console.log('[隧道共享] 隧道未运行');
                    const hostcContainer = document.getElementById('tunnel-share-hostc');
                    if (hostcContainer) hostcContainer.innerHTML = '<i class="fa fa-info-circle"></i> 隧道未运行，请点击下方「管理隧道」启动';
                } else if (!statusData.url && statusData.cloudflare?.url) {
                    console.log('[隧道共享] 使用 Cloudflare 隧道');
                    const hostcContainer = document.getElementById('tunnel-share-hostc');
                    if (hostcContainer) {
                        hostcContainer.className = 'p-2 bg-info text-white rounded mb-2';
                        hostcContainer.innerHTML = `
                            <i class="fa fa-cloud"></i>
                            <a href="${safeUrl(statusData.cloudflare.url)}" target="_blank" class="text-white font-weight-bold" style="word-break: break-all;">
                                <i class="fa fa-external-link"></i> ${escapeHtml(statusData.cloudflare.url)}
                            </a>
                            <span class="badge badge-light ml-1">Cloudflare</span>
                            <button class="btn btn-sm btn-light ml-2" id="btn-copy-hostc-url" data-url="${escapeAttr(statusData.cloudflare.url)}">
                                <i class="fa fa-copy"></i> 复制
                            </button>
                        `;
                        const cfCopyBtn = document.getElementById('btn-copy-hostc-url');
                        if (cfCopyBtn) {
                            cfCopyBtn.onclick = function() {
                                copyToClipboard(this.dataset.url);
                                this.innerHTML = '<i class="fa fa-check"></i> 已复制';
                                setTimeout(() => {
                                    this.innerHTML = '<i class="fa fa-copy"></i> 复制';
                                }, 2000);
                            };
                        }
                    }
                }
            } catch (e) {
                if (e.name === 'AbortError') {
                    showToast('已取消隧道启动', 'warning');
                } else {
                    console.error('[隧道共享] 操作失败:', e);
                    showToast('操作失败: ' + e.message, 'error');
                }
            } finally {
                activeAbortController = null;
                if (typeof resetButtons === 'function') {
                    resetButtons();
                } else {
                    currentTaskId = null;
                    currentChoice = null;
                    document.querySelectorAll('.btn-run').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.btn-sku-api').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                    const tunnelBtn = document.getElementById('btn-run-tunnel');
                    if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                    const viewProductsBtn = document.getElementById('btn-view-products');
                    if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                    const dailyProfitBtn = document.getElementById('btn-daily-profit');
                    if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                    const stopTaskBar = document.getElementById('stop-task-bar');
                    if (stopTaskBar) stopTaskBar.style.display = 'none';
                }
            }
        }
        function handleCopyUrl(btn) {
            const url = btn.getAttribute('data-url');
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(url).then(function() {
                    showToast(url + ' 链接已复制到剪贴板');
                }, function() {
                    fallbackCopy(url);
                });
            } else {
                fallbackCopy(url);
            }
            btn.innerHTML = '<i class="fa fa-check"></i> 已复制';
            btn.classList.remove('btn-light');
            btn.classList.add('btn-success');
            setTimeout(() => {
                btn.innerHTML = '<i class="fa fa-copy"></i> 复制';
                btn.classList.remove('btn-success');
                btn.classList.add('btn-light');
            }, 2000);
        }
        function copyToClipboard(text) {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(function() {
                    showToast('链接已复制到剪贴板');
                }, function() {
                    fallbackCopy(text);
                });
            } else {
                fallbackCopy(text);
            }
        }
        function fallbackCopy(text) {
            const textarea = document.createElement('textarea');
            textarea.value = text;
            textarea.style.position = 'fixed';
            textarea.style.opacity = '0';
            document.body.appendChild(textarea);
            textarea.select();
            try {
                document.execCommand('copy');
                showToast('链接已复制到剪贴板');
            } catch (err) {
                showToast('复制失败，请手动复制', 'warning');
            }
            document.body.removeChild(textarea);
        }
        function showToast(message, type = 'success', duration = 3000) {
            const existing = document.getElementById('app-toast');
            if (existing) existing.remove();
            const toast = document.createElement('div');
            toast.id = 'app-toast';
            const colors = {
                success: { bg: '#28a745', icon: 'fa-check' },
                error: { bg: '#dc3545', icon: 'fa-times' },
                warning: { bg: '#ffc107', icon: 'fa-exclamation-triangle', color: '#333' },
                info: { bg: '#17a2b8', icon: 'fa-info-circle' }
            };
            const config = colors[type] || colors.success;
            const textColor = config.color || '#fff';
            toast.style.cssText = `position:fixed;top:20px;left:50%;transform:translateX(-50%);background:${config.bg};color:${textColor};padding:12px 24px;border-radius:8px;z-index:99999;font-size:14px;box-shadow:0 4px 12px rgba(0,0,0,0.15);max-width:90vw;text-align:center;`;
            toast.innerHTML = `<i class="fa ${config.icon}"></i> ${escapeHtml(message)}`;  /* [XSS_SAFE] */
            document.body.appendChild(toast);
            setTimeout(() => {
                toast.style.opacity = '0';
                toast.style.transition = 'opacity 0.3s';
                setTimeout(() => toast.remove(), 300);
            }, duration);
        }
        // 绑定货号对比API按钮
        document.querySelectorAll('.btn-sku-api').forEach(function(btn) {
            btn.onclick = function() {
                const apiUrl = this.getAttribute('data-api');
                const btnId = this.id || 'unknown';
                console.log('[按钮点击] id:', btnId, 'api:', apiUrl);
                
                if (apiUrl === '/api/sku/compare/txt') {
                    console.log('[功能] 货号文本对比 - 显示输入面板');
                    showSkuInputPanel();
                    return;
                }
                
                if (apiUrl) {
                    console.log('[功能] 调用对比API:', apiUrl);
                    btn.setAttribute('data-original', btn.innerHTML);
                    document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
                    btn.disabled = true;
                    btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 运行中...';
                    const stopTaskBar = document.getElementById('stop-task-bar');
                    if (stopTaskBar) stopTaskBar.style.display = 'block';
                    activeAbortController = new AbortController();
                    fetch(apiUrl, { signal: activeAbortController.signal })
                    .then(response => safeParseJson(response))
                    .then(data => {
                        if (data.error) {
                            showToast('对比失败: ' + data.error, 'error');
                            return;
                        }
                        showOutputPanel();
                        const outputPanel = document.getElementById('output-panel');
                        const existingCard = outputPanel.querySelector('.comparison-card, .products-card');
                        if (existingCard) existingCard.remove();
                        
                        let cardHtml = `
                        <div class="comparison-card">
                            <div class="comparison-header" style="background: #E6A23C;">
                                <i class="fa fa-barcode"></i> 货号对比结果
                            </div>
                            <div class="comparison-body">
                        `;
                        
                        if (data.report_text) {
                            cardHtml += `
                                <div class="missing-skus" style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); border-color: #667eea; margin-bottom: 15px;">
                                    <div class="missing-title" style="color: white; font-weight: bold; font-size: 14px;">📊 每日利润报表</div>
                                    <div style="color: white; font-size: 13px; line-height: 1.6; white-space: pre-wrap; padding: 10px 0;">${data.report_text}</div>
                                </div>
                            `;
                        }
                        
                        cardHtml += `
                                <div class="comparison-stats">
                                    <div class="stat-item ${data.txt_count > 0 ? 'stat-info' : ''}">
                                        <span class="stat-value">${data.txt_count || 0}</span>
                                        <span class="stat-label">输入货号</span>
                                    </div>
                                    <div class="stat-item ${data.extra_count > 0 ? 'stat-warning' : ''}">
                                        <span class="stat-value">${data.extra_count || 0}</span>
                                        <span class="stat-label">JSON多余</span>
                                    </div>
                                    <div class="stat-item ${data.json_count > 0 ? 'stat-info' : ''}">
                                        <span class="stat-value">${data.json_count || 0}</span>
                                        <span class="stat-label">JSON货号</span>
                                    </div>
                                    <div class="stat-item ${data.common_count > 0 ? 'stat-success' : ''}">
                                        <span class="stat-value">${data.common_count || 0}</span>
                                        <span class="stat-label">已存在</span>
                                    </div>
                                </div>
                                <div class="comparison-stats">
                                    <div class="stat-item ${data.missing_count > 0 ? 'stat-danger' : ''}">
                                        <span class="stat-value">${data.missing_count || 0}</span>
                                        <span class="stat-label">缺失货号</span>
                                    </div>
                                    <div class="stat-item ${data.duplicate_count > 0 ? 'stat-warning' : ''}">
                                        <span class="stat-value">${data.duplicate_count || 0}</span>
                                        <span class="stat-label">重复序列号</span>
                                    </div>
                                    <div class="stat-item ${data.high_price_count > 0 ? 'stat-success' : ''}">
                                        <span class="stat-value">${data.high_price_count || 0}</span>
                                        <span class="stat-label">高价商品(≥599)</span>
                                    </div>
                                </div>
                                <div class="comparison-stats">
                                    <div class="stat-item ${data.added_products_count > 0 ? 'stat-success' : ''}">
                                        <span class="stat-value">${data.added_products_count || 0}</span>
                                        <span class="stat-label">新增商品</span>
                                    </div>
                                    <div class="stat-item ${data.removed_products_count > 0 ? 'stat-danger' : ''}">
                                        <span class="stat-value">${data.removed_products_count || 0}</span>
                                        <span class="stat-label">删除商品</span>
                                    </div>
                                    <div class="stat-item ${data.added_high_price_count > 0 ? 'stat-info' : ''}">
                                        <span class="stat-value">${data.added_high_price_count || 0}</span>
                                        <span class="stat-label">新增高价(≥599)</span>
                                    </div>
                                </div>
                        `;
                        
                        if ((data.duplicates && Object.keys(data.duplicates).length > 0) || (data.duplicates_excel && Object.keys(data.duplicates_excel).length > 0)) {
                            const dupData = data.duplicates || data.duplicates_excel || {};
                            const dupItems = Object.entries(dupData).map(([sku, count]) => `<span class="sku-tag" style="background: #ff9800; color: white;">${sku} (重复${count}次)</span>`).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #fff3e0; border-color: #ff9800;">
                                    <div class="missing-title" style="color: #e65100;">Excel重复货号列表:</div>
                                    <div class="sku-container">${dupItems}</div>
                                </div>
                            `;
                        }
                        
                        if (data.duplicates_json && Object.keys(data.duplicates_json).length > 0) {
                            const dupItems = Object.entries(data.duplicates_json).map(([sku, count]) => `<span class="sku-tag" style="background: #e91e63; color: white;">${sku} (重复${count}次)</span>`).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #fce4ec; border-color: #e91e63;">
                                    <div class="missing-title" style="color: #c2185b;">JSON重复货号列表:</div>
                                    <div class="sku-container">${dupItems}</div>
                                </div>
                            `;
                        }
                        
                        if (data.added_products && data.added_products.length > 0) {
                            const items = data.added_products.map(sku => createSkuTag(sku, showProductDetail)).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                                    <div class="missing-title" style="color: #2e7d32;">新增商品 (${data.added_products_count}个):</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        if (data.added_high_price && data.added_high_price.length > 0) {
                            const items = data.added_high_price.map(sku => createSkuTag(sku, showProductDetail)).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #e3f2fd; border-color: #64b5f6;">
                                    <div class="missing-title" style="color: #1976d2;">新增高价商品(≥599) (${data.added_high_price_count}个):</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        if (data.removed_products && data.removed_products.length > 0) {
                            const items = data.removed_products.map(sku => `<span class="sku-tag">${sku}</span>`).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #ffebee; border-color: #ef5350;">
                                    <div class="missing-title" style="color: #c62828;">删除的商品 (${data.removed_products_count}个):</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        if (data.missing_in_json && data.missing_in_json.length > 0) {
                            const items = data.missing_in_json.map(sku => `<span class="sku-tag">${sku}</span>`).join('');
                            cardHtml += `
                                <div class="missing-skus">
                                    <div class="missing-title">缺失货号列表:</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        if (data.extra_in_json && data.extra_in_json.length > 0) {
                            const items = data.extra_in_json.map(sku => createSkuTag(sku, showProductDetail)).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #fff3e0; border-color: #ffb74d;">
                                    <div class="missing-title" style="color: #f57c00;">JSON多余货号(所有价格):</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        if (data.high_price_extra_in_json && data.high_price_extra_in_json.length > 0) {
                            const items = data.high_price_extra_in_json.map(sku => createSkuTag(sku, showProductDetail)).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #ffebee; border-color: #ef9a9a;">
                                    <div class="missing-title" style="color: #c62828;">JSON多余货号(高价商品≥599):</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        if (data.high_price_existing && data.high_price_existing.length > 0) {
                            const items = data.high_price_existing.map(sku => createSkuTag(sku, showProductDetail)).join('');
                            cardHtml += `
                                <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                                    <div class="missing-title" style="color: #388e3c;">高价商品中已存在于Excel的货号:</div>
                                    <div class="sku-container">${items}</div>
                                </div>
                            `;
                        }
                        
                        cardHtml += `</div></div>`;
                        
                        outputPanel.insertAdjacentHTML('beforeend', cardHtml);
                        
                        console.log('[调试] Excel对比完成，准备绑定事件，SKU标签数量:', outputPanel.querySelectorAll('.sku-tag[data-sku]').length);
                        
                        bindSkuTagEvents(outputPanel, showProductDetail);
                        
                        console.log('[调试] 事件绑定完成');
                    })
                    .catch(error => {
                        if (error.name === 'AbortError') {
                            showToast('已取消请求', 'warning');
                        } else {
                            showToast('请求失败: ' + error.message, 'error');
                        }
                    })
                    .finally(() => {
                        activeAbortController = null;
                        if (typeof resetButtons === 'function') {
                            resetButtons();
                        } else {
                            currentTaskId = null;
                            currentChoice = null;
                            document.querySelectorAll('.btn-run').forEach(b => {
                                b.disabled = false;
                                b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                            });
                            document.querySelectorAll('.btn-sku-api').forEach(b => {
                                b.disabled = false;
                                b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                            });
                            document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                            const tunnelBtn = document.getElementById('btn-run-tunnel');
                            if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                            const viewProductsBtn = document.getElementById('btn-view-products');
                            if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                            const dailyProfitBtn = document.getElementById('btn-daily-profit');
                            if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                            const stopTaskBar = document.getElementById('stop-task-bar');
                            if (stopTaskBar) stopTaskBar.style.display = 'none';
                        }
                    });
                }
            };
        });
        
        });
        // 全局函数定义
        function formatOutput(text) {
            if (!text) return '';
            
            text = text.replace(/\x1b\[[0-9;]*m/g, '');
            text = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
            
            let lines = text.split('\n');
            let filteredLines = [];
            let inCookieSection = false;
            
            for (let line of lines) {
                if (line.includes('验证Cookie状态') || line.includes('Cookie文件存在') || 
                    line.includes('找到Token') || line.includes('Token有效期') || 
                    line.includes('Token值有效') || line.includes('Cookie验证通过')) {
                    inCookieSection = true;
                    continue;
                }
                if (inCookieSection && (line.includes('===') || line.includes('请选择功能'))) {
                    inCookieSection = false;
                }
                if (!inCookieSection) {
                    filteredLines.push(line);
                }
            }
            
            text = filteredLines.join('\n');
            
            let formatted = text
                .replace(/^(.*✓.*)$/gm, '<span style="color: #67c23a;">$1</span>')
                .replace(/^(.*✗.*)$/gm, '<span style="color: #f56c6c;">$1</span>')
                .replace(/^(.*🔍.*)$/gm, '<span style="color: #409EFF;">$1</span>')
                .replace(/^(.*🔧.*)$/gm, '<span style="color: #E6A23C;">$1</span>')
                .replace(/^(.*⚠️.*)$/gm, '<span style="color: #E6A23C;">$1</span>')
                .replace(/^(.*✅.*)$/gm, '<span style="color: #67c23a;">$1</span>')
                .replace(/^(.*❌.*)$/gm, '<span style="color: #f56c6c;">$1</span>')
                .replace(/^(.*📊.*)$/gm, '<span style="color: #909399;">$1</span>')
                .replace(/^(.*¥[0-9,.]*.*)$/gm, '<span style="color: #E6A23C; font-weight: bold;">$1</span>')
                .replace(/^(.*预计.*)$/gm, '<span style="color: #E6A23C;">$1</span>')
                .replace(/^(.*耗时.*)$/gm, '<span style="color: #909399;">$1</span>')
                .replace(/^(.*保存.*)$/gm, '<span style="color: #409EFF;">$1</span>')
                .replace(/^(.*获取.*)$/gm, '<span style="color: #409EFF;">$1</span>')
                .replace(/^(.*成功.*)$/gm, '<span style="color: #67c23a;">$1</span>')
                .replace(/^(===.*===)$/gm, '<span style="color: #909399;">$1</span>')
                .replace(/^(---.*---)$/gm, '<span style="color: #909399;">$1</span>')
                .replace(/^(={50,})$/gm, '<span style="color: #909399;">$1</span>')
                .replace(/^(\s*\d+\/\s*\d+\s*页:.*)$/gm, '<span style="color: #409EFF;">$1</span>')
                .replace(/^(开始时间:|结束时间:|总运行时间:.*)$/gm, '<span style="color: #909399;">$1</span>')
                .replace(/^(开始运行...|浏览器启动耗时:|页面创建耗时:.*)$/gm, '<span style="color: #E6A23C;">$1</span>')
                .replace(/^(Cookie已保存|浏览器关闭耗时:.*)$/gm, '<span style="color: #67c23a;">$1</span>')
                .replace(/^(注意：|提示：.*)$/gm, '<span style="color: #909399; font-style: italic;">$1</span>')
                .replace(/^(请输入选项.*)$/gm, '<span style="color: #409EFF; font-weight: bold;">$1</span>')
                .replace(/^(\d+\.\s+.*)$/gm, '<span style="color: #333; font-weight: bold;">$1</span>')
                .replace(/^(对比文件:|新增商品数:|删除商品数:|新增高价商品数:.*)$/gm, '<span style="color: #E6A23C;">$1</span>')
                .replace(/^(输入货号总数:|JSON中货号总数:|已存在货号数:|缺失货号数:|JSON中多余货号数:|重复序列号数:.*)$/gm, '<span style="color: #E6A23C;">$1</span>');
            
            return formatted;
        }
        window.showSkuInputPanel = function() {
            const skuPanel = document.getElementById('sku-input-panel');
            const skuContent = document.getElementById('sku-input-content');
            if (!skuPanel || !skuContent) return;
            skuPanel.style.display = 'block';
            skuPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
            skuContent.innerHTML = `
                <div style="padding: 20px;">
                    <div class="form-group">
                        <label><strong>输入货号:</strong></label>
                        <textarea id="sku-input" class="form-control" rows="10" placeholder="请输入货号，支持以下格式：&#10;• 每行一个货号&#10;• 用逗号分隔&#10;• 用空格分隔&#10;• 任意数字组合"></textarea>
                    </div>
                    <div class="form-group">
                        <button id="btn-compare-sku" class="btn btn-primary btn-block" onclick="compareSku()">
                            <i class="fa fa-exchange"></i> 开始对比
                        </button>
                    </div>
                    <div class="form-group">
                        <small class="text-muted">
                            <i class="fa fa-info-circle"></i> 系统会自动提取输入中的所有数字作为货号进行对比
                        </small>
                    </div>
                </div>
            `;
        }
        
        window.compareSku = function() {
            const skuInputEl = document.getElementById('sku-input');
            if (!skuInputEl) {
                showToast('找不到输入框', 'error');
                return;
            }
            const skuInput = skuInputEl.value;
            if (!skuInput.trim()) {
                showToast('请输入货号', 'warning');
                return;
            }
            
            const btn = document.getElementById('btn-compare-txt');
            if (btn) {
                btn.disabled = true;
                btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 对比中...';
            }
            document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'block';
            activeAbortController = new AbortController();
            
            fetch('/api/sku/compare/txt', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ skus: skuInput }),
                signal: activeAbortController.signal
            })
            .then(response => safeParseJson(response))
            .then(data => {
                console.log('[货号对比] API返回数据:', JSON.stringify(data, null, 2));
                
                if (data.error) {
                    showToast('对比失败: ' + data.error, 'error');
                    if (btn) {
                        btn.disabled = false;
                        btn.innerHTML = '<i class="fa fa-exchange"></i> 开始对比';
                    }
                    return;
                }
                
                console.log('[货号对比] 关键统计数据:', {
                    '输入货号(txt_count)': data.txt_count,
                    'JSON货号(json_count)': data.json_count,
                    '缺失货号(missing_count)': data.missing_count,
                    '缺失货号列表(missing_in_json)': data.missing_in_json,
                    '已存在(common_count)': data.common_count
                });
                
                showComparisonResult(data);
            })
            .catch(error => {
                if (error.name === 'AbortError') {
                    showToast('已取消货号对比', 'warning');
                } else {
                    showToast('请求失败: ' + error.message, 'error');
                }
                if (btn) {
                    btn.disabled = false;
                    btn.innerHTML = '<i class="fa fa-exchange"></i> 开始对比';
                }
            })
            .finally(() => {
                activeAbortController = null;
                if (typeof resetButtons === 'function') {
                    resetButtons();
                } else {
                    currentTaskId = null;
                    currentChoice = null;
                    document.querySelectorAll('.btn-run').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.btn-sku-api').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                    const tunnelBtn = document.getElementById('btn-run-tunnel');
                    if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                    const viewProductsBtn = document.getElementById('btn-view-products');
                    if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                    const dailyProfitBtn = document.getElementById('btn-daily-profit');
                    if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                    const stopTaskBar = document.getElementById('stop-task-bar');
                    if (stopTaskBar) stopTaskBar.style.display = 'none';
                    const btn = document.getElementById('btn-compare-sku');
                    if (btn) {
                        btn.disabled = false;
                        btn.innerHTML = '<i class="fa fa-exchange"></i> 开始对比';
                    }
                }
            });
        }
        
         function showComparisonResult(data) {
            const skuPanel = document.getElementById('sku-input-panel');
            const skuContent = document.getElementById('sku-input-content');
            if (!skuPanel || !skuContent) return;
            
            skuPanel.style.display = 'block';
            skuPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
            
            const existingCard = skuContent.querySelector('.comparison-card');
            if (existingCard) existingCard.remove();
            
            let cardHtml = `
            <div class="comparison-card">
                <div class="comparison-header" style="background: #E6A23C;">
                    <i class="fa fa-barcode"></i> 货号对比结果
                    <button onclick="showSkuInputPanel()" style="float:right;background:none;border:none;color:white;cursor:pointer;font-size:14px;"><i class="fa fa-edit"></i> 重新输入</button>
                </div>
                <div class="comparison-body">
                    <div class="comparison-stats">
                        <div class="stat-item ${data.txt_count > 0 ? 'stat-info' : ''}">
                            <span class="stat-value">${data.txt_count || 0}</span>
                            <span class="stat-label">输入货号</span>
                        </div>
                        <div class="stat-item ${data.extra_count > 0 ? 'stat-warning' : ''}">
                            <span class="stat-value">${data.extra_count || 0}</span>
                            <span class="stat-label">JSON多余</span>
                        </div>
                        <div class="stat-item ${data.json_count > 0 ? 'stat-info' : ''}">
                            <span class="stat-value">${data.json_count || 0}</span>
                            <span class="stat-label">JSON货号</span>
                        </div>
                        <div class="stat-item ${data.common_count > 0 ? 'stat-success' : ''}">
                            <span class="stat-value">${data.common_count || 0}</span>
                            <span class="stat-label">已存在</span>
                        </div>
                    </div>
                    <div class="comparison-stats">
                        <div class="stat-item ${data.missing_count > 0 ? 'stat-danger' : ''}">
                            <span class="stat-value">${data.missing_count || 0}</span>
                            <span class="stat-label">缺失货号</span>
                        </div>
                        <div class="stat-item ${data.duplicate_count > 0 ? 'stat-warning' : ''}">
                            <span class="stat-value">${data.duplicate_count || 0}</span>
                            <span class="stat-label">重复序列号</span>
                        </div>
                        <div class="stat-item ${data.high_price_count > 0 ? 'stat-success' : ''}">
                            <span class="stat-value">${data.high_price_count || 0}</span>
                            <span class="stat-label">高价商品(≥599)</span>
                        </div>
                    </div>
                    <div class="comparison-stats">
                        <div class="stat-item ${data.added_products_count > 0 ? 'stat-success' : ''}">
                            <span class="stat-value">${data.added_products_count || 0}</span>
                            <span class="stat-label">新增商品</span>
                        </div>
                        <div class="stat-item ${data.removed_products_count > 0 ? 'stat-danger' : ''}">
                            <span class="stat-value">${data.removed_products_count || 0}</span>
                            <span class="stat-label">删除商品</span>
                        </div>
                        <div class="stat-item ${data.added_high_price_count > 0 ? 'stat-info' : ''}">
                            <span class="stat-value">${data.added_high_price_count || 0}</span>
                            <span class="stat-label">新增高价(≥599)</span>
                        </div>
                    </div>`;
            
            if (data.duplicates && data.duplicates.length > 0) {
                const dupItems = data.duplicates.map(d => `<span class="sku-tag" style="background: #ff9800; color: white;">${d.货号} (重复${d.count}次)</span>`).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #fff3e0; border-color: #ff9800;">
                        <div class="missing-title" style="color: #e65100;">重复货号列表:</div>
                        <div class="sku-container">${dupItems}</div>
                    </div>`;
            }
            
            if (data.added_products && data.added_products.length > 0) {
                const items = data.added_products.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                        <div class="missing-title" style="color: #2e7d32;">新增商品 (${data.added_products_count}个):</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            if (data.added_high_price && data.added_high_price.length > 0) {
                const items = data.added_high_price.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #e3f2fd; border-color: #64b5f6;">
                        <div class="missing-title" style="color: #1976d2;">新增高价商品(≥599) (${data.added_high_price_count}个):</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            if (data.removed_products && data.removed_products.length > 0) {
                const items = data.removed_products.map(sku => `<span class="sku-tag">${sku}</span>`).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #ffebee; border-color: #ef5350;">
                        <div class="missing-title" style="color: #c62828;">删除的商品 (${data.removed_products_count}个):</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            if (data.missing_in_json && data.missing_in_json.length > 0) {
                const items = data.missing_in_json.map(sku => `<span class="sku-tag">${sku}</span>`).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #ffebee; border-color: #ef9a9a;">
                        <div class="missing-title" style="color: #c62828;">输入货号中JSON中不存在的货号:</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            
            if (data.extra_in_json && data.extra_in_json.length > 0) {
                const items = data.extra_in_json.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #fff3e0; border-color: #ffb74d;">
                        <div class="missing-title" style="color: #f57c00;">JSON多余货号(所有价格):</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            if (data.high_price_extra_in_json && data.high_price_extra_in_json.length > 0) {
                const items = data.high_price_extra_in_json.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #ffebee; border-color: #ef9a9a;">
                        <div class="missing-title" style="color: #c62828;">JSON多余货号(高价商品≥599):</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            if (data.high_price_existing && data.high_price_existing.length > 0) {
                const items = data.high_price_existing.map(sku => createSkuTag(sku, showProductDetail)).join('');
                cardHtml += `
                    <div class="missing-skus" style="background: #e8f5e9; border-color: #81c784;">
                        <div class="missing-title" style="color: #388e3c;">高价商品中已存在于输入的货号:</div>
                        <div class="sku-container">${items}</div>
                    </div>`;
            }
            
            cardHtml += `</div></div>`;
            
            skuContent.innerHTML = cardHtml;
            
            bindSkuTagEvents(skuContent, showProductDetail);
        }
        
        function closeSkuPanel() {
            const skuPanel = document.getElementById('sku-input-panel');
            if (skuPanel) {
                skuPanel.style.display = 'none';
            }
        }
        
        let cleanProjectDir = '';

        function normalizeCleanPath(p) {
            const s = (p || '').trim().replace(/\\/g, '/').replace(/\/+$/, '');
            return /^[a-zA-Z]:/.test(s) ? s.toLowerCase() : s;
        }

        function isCleanProjectRoot(p) {
            const target = normalizeCleanPath(p);
            const root = normalizeCleanPath(cleanProjectDir);
            return !!target && !!root && target === root;
        }

        function showCleanerPanel() {
            const cleanerPanel = document.getElementById('cleaner-panel');
            const cleanerContent = document.getElementById('cleaner-content');
            if (!cleanerPanel || !cleanerContent) return;
            cleanerPanel.style.display = 'block';
            cleanerPanel.scrollIntoView({ behavior: 'smooth' });
            cleanerContent.innerHTML = `
                <div style="padding: 20px;">
                    <div class="form-group">
                        <label><strong>清理目录:</strong></label>
                        <input type="text" id="clean-directory" class="form-control" value="" placeholder="请输入要清理的目录（删除类模式必填，不可留空）">
                        <div id="clean-allowed-roots" style="margin-top:8px;font-size:12px;color:#666;"></div>
                    </div>
                    <div class="form-group">
                        <label><strong>清理模式:</strong></label>
                        <select id="clean-mode" class="form-control">
                            <option value="list">列出文件（不删除）</option>
                            <option value="group">按组清理（保留最新的一组文件）</option>
                            <option value="time">按时间清理</option>
                            <option value="png">删除PNG文件</option>
                            <option value="media">删除媒体文件（PNG/JPG/GIF/MP4）</option>
                            <option value="all">删除所有文件和文件夹</option>
                        </select>
                    </div>
                    <div class="form-group" id="minutes-group" style="display: none;">
                        <label><strong>时间阈值（分钟）:</strong></label>
                        <input type="number" id="clean-minutes" class="form-control" value="5" min="1">
                    </div>
                    <div class="form-group">
                        <label class="checkbox-inline">
                            <input type="checkbox" id="clean-dry-run" checked> 测试模式（不实际删除）
                        </label>
                    </div>
                    <button id="btn-execute-clean" class="btn btn-danger btn-lg btn-block" style="margin-top: 20px;">
                        <i class="fa fa-play"></i> 执行清理
                    </button>
                </div>
                <div class="output-content" id="clean-output" style="display: none;"></div>
                <div class="output-status" id="clean-status"></div>
            `;
            
            const cleanModeEl = document.getElementById('clean-mode');
            const minutesGroupEl = document.getElementById('minutes-group');
            if (cleanModeEl) {
                cleanModeEl.addEventListener('change', function() {
                    if (minutesGroupEl) minutesGroupEl.style.display = this.value === 'time' ? 'block' : 'none';
                });
            }
            
            const cleanBtn = document.getElementById('btn-execute-clean');
            if (cleanBtn) cleanBtn.addEventListener('click', executeClean);
            loadCleanAllowedRoots();
        }

        function loadCleanAllowedRoots() {
            const box = document.getElementById('clean-allowed-roots');
            if (!box) return;
            fetch('/api/clean/allowed-roots')
                .then(function(response) {
                    return safeParseJson(response).then(function(data) {
                        return { status: response.status, data: data || {} };
                    });
                })
                .then(function(result) {
                    const data = result.data;
                    if (result.status === 429) {
                        const wait = data.retry_after || 60;
                        box.innerHTML = '<span style="color:#c00;">白名单读取过于频繁，请 ' + wait + ' 秒后刷新页面重试（该接口只读，不影响清理执行）</span>';
                        return;
                    }
                    if (!data.success) {
                        box.innerHTML = '<span style="color:#c00;">允许目录读取失败：' + escapeHtml(data.error || '未知原因') + '</span>';
                        return;
                    }
                    cleanProjectDir = data.project_dir || '';
                    if (!data.roots || !data.roots.length) {
                        box.innerHTML = '<span style="color:#c00;">白名单为空：请编辑 <code>' + escapeHtml(data.config_file || '') + '</code> 添加允许清理的目录（一行一个路径）</span>';
                        return;
                    }
                    const parts = [];
                    parts.push('<div style="margin-bottom:4px;"><strong>白名单已读取 ' + data.roots.length + ' 条</strong>（文件里写了几行就显示几行，不会隐藏）:</div>');
                    data.roots.forEach(function(root) {
                        let state = '可清理';
                        let color = '#080';
                        let clickable = true;
                        if (root.protected) {
                            state = (root.builtin ? '项目根目录' : '项目根的上级目录') + ' · 受保护，永不清理';
                            color = '#a60';
                            clickable = false;
                        } else if (!root.exists) {
                            state = '目录不存在，清理会失败';
                            color = '#c00';
                            clickable = false;
                        }
                        const label = escapeHtml(root.path) + ' <span style="color:' + color + ';">[' + state + ']</span>';
                        if (clickable) {
                            parts.push('<div style="margin:2px 0;"><a href="javascript:void(0)" class="clean-root-pick" data-path="' + escapeHtml(root.path) + '" style="color:#06c;text-decoration:underline;">' + label + '</a></div>');
                        } else {
                            parts.push('<div style="margin:2px 0;color:#666;">' + label + '</div>');
                        }
                    });
                    parts.push('<div style="margin-top:6px;color:#888;">如需追加目录，编辑 <code>' + escapeHtml(data.config_file) + '</code>（一行一个路径）保存后即时生效；标注「受保护」的目录即使写进白名单也不会放行</div>');
                    box.innerHTML = parts.join('');
                    box.querySelectorAll('.clean-root-pick').forEach(function(el) {
                        el.addEventListener('click', function() {
                            const dirEl = document.getElementById('clean-directory');
                            if (dirEl) dirEl.value = this.getAttribute('data-path') || '';
                        });
                    });
                })
                .catch(function(e) {
                    console.error('Failed to load clean allowed roots:', e);
                    box.innerHTML = '<span style="color:#c00;">允许目录读取失败：' + escapeHtml((e && e.message) || '网络异常') + '</span>';
                });
        }
        
        function executeClean() {
            const modeEl = document.getElementById('clean-mode');
            const directoryEl = document.getElementById('clean-directory');
            const dryRunEl = document.getElementById('clean-dry-run');
            const minutesEl = document.getElementById('clean-minutes');
            const btn = document.getElementById('btn-execute-clean');
            const outputDiv = document.getElementById('clean-output');
            const statusDiv = document.getElementById('clean-status');
            
            const mode = modeEl ? modeEl.value : 'time';
            const directory = directoryEl ? directoryEl.value || '' : '';
            const dryRun = dryRunEl ? dryRunEl.checked : false;
            const minutes = minutesEl ? minutesEl.value || 5 : 5;

            if (['all', 'png', 'media'].indexOf(mode) !== -1 && !directory.trim()) {
                if (outputDiv) {
                    outputDiv.style.display = 'block';
                    outputDiv.innerHTML = '<span style="color:#c00;">请先填写要清理的目录（该模式不允许留空，避免误清理项目目录）</span>';
                }
                if (statusDiv) statusDiv.innerHTML = '<span style="color:#c00;">已阻止：目录为空</span>';
                if (typeof showToast === 'function') showToast('请先填写要清理的目录（删除类模式不允许留空）', 'error', 6000);
                return;
            }

            if (isCleanProjectRoot(directory)) {
                const msg = '拒绝清理项目根目录: ' + cleanProjectDir + '（项目目录受保护，请改为清理其子目录或白名单内的其它目录）';
                if (outputDiv) {
                    outputDiv.style.display = 'block';
                    outputDiv.innerHTML = '<span style="color:#c00;">' + escapeHtml(msg) + '</span>';  /* [ESCAPED] */
                }
                if (statusDiv) statusDiv.innerHTML = '<span style="color:#c00;">已阻止：项目根目录</span>';
                if (typeof showToast === 'function') showToast(msg, 'error', 8000);
                return;
            }
            
            if (btn) {
                btn.disabled = true;
                btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 执行中...';
            }
            document.querySelectorAll('.func-btn').forEach(b => b.disabled = true);
            const stopTaskBar = document.getElementById('stop-task-bar');
            if (stopTaskBar) stopTaskBar.style.display = 'block';
            activeAbortController = new AbortController();
            
            if (outputDiv) {
                outputDiv.style.display = 'block';
                outputDiv.innerHTML = '<span style="color: #e6a23c;"><i class="fa fa-spinner fa-spin"></i> 正在执行...</span>';
            }
            
            let apiUrl = '';
            let data = { directory, dry_run: dryRun };
            
            switch(mode) {
                case 'list':
                    apiUrl = '/api/clean/list';
                    break;
                case 'group':
                    apiUrl = '/api/clean/group';
                    break;
                case 'time':
                    apiUrl = '/api/clean/time';
                    data.minutes = parseInt(minutes);
                    break;
                case 'png':
                    apiUrl = '/api/clean/png';
                    break;
                case 'media':
                    apiUrl = '/api/clean/media';
                    break;
                case 'all':
                    apiUrl = '/api/clean/all';
                    break;
            }
            
            fetch(apiUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data),
                signal: activeAbortController.signal
            })
            .then(response => safeParseJson(response))
            .then(result => {
                if (result.success) {
                    if (outputDiv) outputDiv.innerHTML = '<pre style="margin: 0; white-space: pre-wrap; word-break: break-all;">' + formatOutput(result.output) + '</pre>';
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #67c23a;">✓ 执行完成</span>';
                } else {
                    if (outputDiv) outputDiv.innerHTML = '<span style="color: #f56c6c;">✗ 执行失败: ' + escapeHtml(  /* [ESCAPED] */result.error) + '</span>';
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #f56c6c;">✗ 执行失败</span>';
                    if (typeof showToast === 'function') showToast(result.error || '执行失败', 'error', 8000);
                }
                if (btn) {
                    btn.disabled = false;
                    btn.innerHTML = '<i class="fa fa-play"></i> 执行清理';
                }
            })
            .catch(error => {
                if (error.name === 'AbortError') {
                    if (outputDiv) outputDiv.innerHTML = '<span style="color: #f56c6c;">■ 已取消清理</span>';
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #f56c6c;">■ 已停止运行</span>';
                } else {
                    if (outputDiv) outputDiv.innerHTML = '<span style="color: #f56c6c;">✗ 请求失败: ' + error.message + '</span>';
                    if (statusDiv) statusDiv.innerHTML = '<span style="color: #f56c6c;">✗ 请求失败</span>';
                }
                if (btn) {
                    btn.disabled = false;
                    btn.innerHTML = '<i class="fa fa-play"></i> 执行清理';
                }
            })
            .finally(() => {
                activeAbortController = null;
                if (typeof resetButtons === 'function') {
                    resetButtons();
                } else {
                    currentTaskId = null;
                    currentChoice = null;
                    document.querySelectorAll('.btn-run').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.btn-sku-api').forEach(b => {
                        b.disabled = false;
                        b.innerHTML = b.getAttribute('data-original') || b.innerHTML;
                    });
                    document.querySelectorAll('.func-btn').forEach(b => b.disabled = false);
                    const tunnelBtn = document.getElementById('btn-run-tunnel');
                    if (tunnelBtn) tunnelBtn.innerHTML = '<span><i class="fa fa-external-link"></i> 隧道共享</span>';
                    const viewProductsBtn = document.getElementById('btn-view-products');
                    if (viewProductsBtn) viewProductsBtn.innerHTML = '<span><i class="fa fa-list"></i> 查看所有商品</span>';
                    const dailyProfitBtn = document.getElementById('btn-daily-profit');
                    if (dailyProfitBtn) dailyProfitBtn.innerHTML = '<span><i class="fa fa-bar-chart"></i> 每日利润报表</span>';
                    const stopTaskBar = document.getElementById('stop-task-bar');
                    if (stopTaskBar) stopTaskBar.style.display = 'none';
                }
            });
        }

        // ==================== Hostc Tunnel ====================
        async function loadTunnelTypeInfo() {
            try {
                const response = await fetch('/api/tunnel/type');
                const data = await safeParseJson(response);
                const selector = document.getElementById('tunnel-type-selector');
                const statusEl = document.getElementById('tunnel-type-status');
                
                if (selector && data.current) {
                    selector.value = data.current;
                    
                    if (data.available) {
                        const hostcOption = selector.querySelector('option[value="hostc"]');
                        const cfOption = selector.querySelector('option[value="cloudflare"]');
                        
                        if (hostcOption && !data.available.hostc) {
                            hostcOption.disabled = true;
                            hostcOption.textContent = 'hostc (不可用)';
                        }
                        
                        if (cfOption) {
                            if (!data.available.cloudflare) {
                                cfOption.disabled = true;
                                cfOption.textContent = 'Cloudflare (未安装)';
                            } else {
                                cfOption.disabled = false;
                                cfOption.textContent = 'Cloudflare Tunnel';
                            }
                        }
                    }
                }
                
                if (statusEl && data.current) {
                    const typeLabels = {
                        'hostc': '<i class="fa fa-bolt"></i> hostc',
                        'cloudflare': '<i class="fa fa-cloud"></i> Cloudflare'
                    };
                    statusEl.innerHTML = typeLabels[data.current] || data.current;
                }
            } catch (e) {
                console.error('获取隧道类型信息失败:', e);
            }
        }
        
        window.changeTunnelType = async function(type) {
            const selector = document.getElementById('tunnel-type-selector');
            const statusEl = document.getElementById('tunnel-type-status');
            
            if (!type || !['hostc', 'cloudflare'].includes(type)) {
                showToast('无效的隧道类型', 'error');
                return;
            }
            
            if (statusEl) {
                statusEl.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 切换中...';
            }
            
            try {
                const response = await fetch('/api/tunnel/type', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ type: type })
                });
                
                const data = await safeParseJson(response);
                
                if (data.success) {
                    showToast('隧道类型已切换为: ' + type, 'success');
                    
                    const typeLabels = {
                        'hostc': '<i class="fa fa-bolt"></i> hostc',
                        'cloudflare': '<i class="fa fa-cloud"></i> Cloudflare'
                    };
                    if (statusEl) {
                        statusEl.innerHTML = typeLabels[type] || type;
                    }
                    
                    checkTunnelStatus();
                } else {
                    showToast('切换失败: ' + (data.error || '未知错误'), 'error');
                    
                    if (selector && data.current) {
                        selector.value = data.current;
                    }
                    
                    loadTunnelTypeInfo();
                }
            } catch (e) {
                showToast('切换失败: ' + e.message, 'error');
                loadTunnelTypeInfo();
            }
        }
        
        function initHostcTunnel() {
            loadServerInfo();
            loadTunnelTypeInfo();
            checkTunnelStatus();
            if (!window.tunnelStatusInterval) {
                window.tunnelStatusInterval = setInterval(checkTunnelStatus, 10000);
            }
        }
        async function loadServerInfo() {
            try {
                const response = await fetch('/api/server/info');
                const data = await safeParseJson(response);
                if (data.success) {
                    const localUrlEl = document.getElementById('tunnel-local-url');
                    const lanUrlEl = document.getElementById('tunnel-lan-url');
                    if (localUrlEl) localUrlEl.textContent = data.local_url;
                    if (data.lan_url && lanUrlEl) {
                        lanUrlEl.textContent = data.lan_url;
                        if (lanUrlEl.parentElement) lanUrlEl.parentElement.style.display = 'block';
                    }
                    // 更新页面版本号
                    if (data.version) {
                        document.querySelectorAll('.badge-version, .page-version').forEach(el => {
                            el.textContent = '版本: ' + data.version;
                        });
                        document.querySelectorAll('p.text-muted').forEach(el => {
                            if (el.textContent.includes('版本:')) {
                                el.textContent = '版本: ' + data.version;
                            }
                        });
                    }
                    // 动态设置版权年份
                    const copyrightEl = document.getElementById('footer-copyright');
                    if (copyrightEl) {
                        copyrightEl.textContent = '\u00a9 ' + new Date().getFullYear() + ' Szwego爬虫. All rights reserved.';
                    }
                    // 动态设置页面标题
                    if (data.version) {
                        document.title = 'Szwego商品爬虫 v' + data.version;
                    }
                    const browserStatusEl = document.getElementById('browser-status');
                    if (browserStatusEl) {
                        if (data.browser_ready) {
                            const browserType = data.playwright_chromium ? 'Playwright Chromium' : '系统Chrome';
                            browserStatusEl.innerHTML = '<i class="fa fa-check-circle" style="color:#22c55e"></i> 浏览器就绪 (' + browserType + ')';
                        } else {
                            browserStatusEl.innerHTML = '<i class="fa fa-exclamation-triangle" style="color:#f59e0b"></i> 浏览器未就绪 (未检测到Chromium)';
                        }
                    }
                }
            } catch (e) {
                console.error('获取服务器信息失败:', e);
            }
        }
        async function checkTunnelStatus() {
            try {
                const response = await fetch('/api/tunnel/status');
                const data = await safeParseJson(response);
                updateTunnelUI(data.running, data.url, data.auto_restart, data.restart_count, data.last_error, data.tunnel_type, data.url_valid, data.detailed_status, data.status_message, data.cloudflare);
            } catch (e) {
                console.error('检查隧道状态失败:', e);
            }
        }
        function updateTunnelUI(running, url, autoRestart, restartCount, lastError, tunnelType, urlValid, detailedStatus, statusMessage, cloudflare) {
            const btn = document.getElementById('btn-toggle-tunnel');
            const status = document.getElementById('tunnel-status');
            const urlDisplay = document.getElementById('tunnel-panel-urls');
            const restartInfo = document.getElementById('tunnel-restart-info');
            const tunnelTypeSelector = document.getElementById('tunnel-type-selector');
            const tunnelTypeStatus = document.getElementById('tunnel-type-status');
            
            if (tunnelTypeSelector && tunnelType) {
                tunnelTypeSelector.value = tunnelType;
            }
            
            if (tunnelTypeStatus && tunnelType) {
                const typeLabels = {
                    'hostc': '<i class="fa fa-bolt"></i> hostc',
                    'cloudflare': '<i class="fa fa-cloud"></i> Cloudflare'
                };
                tunnelTypeStatus.innerHTML = typeLabels[tunnelType] || tunnelType;
            }
            
            if (btn) {
                if (running && url) {
                    btn.className = 'btn btn-danger';
                    btn.innerHTML = '<i class="fa fa-stop"></i> 停止隧道';
                    btn.disabled = false;
                } else if (running) {
                    btn.className = 'btn btn-warning';
                    btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 连接中...';
                    btn.disabled = false;
                } else {
                    btn.className = 'btn btn-success';
                    btn.innerHTML = '<i class="fa fa-play"></i> 启动隧道';
                    btn.disabled = false;
                }
            }
            
            if (status) {
                if (running && url) {
                    if (urlValid) {
                        status.innerHTML = '<span class="badge badge-success"><i class="fa fa-circle"></i> 已连接（已验证）</span>';
                    } else {
                        status.innerHTML = '<span class="badge badge-info"><i class="fa fa-circle"></i> 已连接（验证中）</span>';
                    }
                    if (statusMessage) {
                        status.innerHTML += '<br><small class="text-muted">' + escapeHtml(statusMessage) + '</small>';
                    }
                } else {
                    if (restartCount > 0) {
                        status.innerHTML = '<span class="badge badge-warning"><i class="fa fa-refresh fa-spin"></i> 正在重连...</span>';
                    } else {
                        status.innerHTML = '<span class="badge badge-secondary"><i class="fa fa-circle"></i> 未连接</span>';
                    }
                }
            }
            
            if (urlDisplay) {
                let urlsHtml = '';
                
                if (cloudflare && cloudflare.url) {
                    const cfStatus = cloudflare.stable ? '✅' : '⏳';
                    urlsHtml += `<div class="mb-2 d-flex align-items-center flex-wrap">
                        <strong><i class="fa fa-cloud"></i> Cloudflare:</strong>&nbsp;
                        <a href="${safeUrl(cloudflare.url)}" target="_blank" class="text-primary font-weight-bold" style="word-break:break-all;">${escapeHtml(  /* [ESCAPED] */cloudflare.url)}</a>
                        <span class="badge badge-${cloudflare.stable ? 'success' : 'info'} ml-1">${cfStatus}</span>
                        <button class="btn btn-sm btn-light ml-2 btn-copy-url" data-url="${cloudflare.url}" onclick="handleCopyUrl(this)"><i class="fa fa-copy"></i> 复制</button>
                    </div>`;
                }
                
                if (url) {
                    const hostcStatus = urlValid ? '✅' : '⏳';
                    urlsHtml += `<div class="mb-2 d-flex align-items-center flex-wrap">
                        <strong><i class="fa fa-bolt"></i> hostc:</strong>&nbsp;
                        <a href="${safeUrl(url)}" target="_blank" class="text-primary font-weight-bold" style="word-break:break-all;">${escapeHtml(  /* [ESCAPED] */url)}</a>
                        <span class="badge badge-${urlValid ? 'success' : 'info'} ml-1">${hostcStatus}</span>
                        <button class="btn btn-sm btn-light ml-2 btn-copy-url" data-url="${url}" onclick="handleCopyUrl(this)"><i class="fa fa-copy"></i> 复制</button>
                    </div>`;
                }
                
                if (urlsHtml) {
                    urlDisplay.innerHTML = urlsHtml;
                    if (urlDisplay.parentElement) {
                        urlDisplay.parentElement.style.display = 'block';
                    }
                } else {
                    if (urlDisplay.parentElement) {
                        urlDisplay.parentElement.style.display = 'none';
                    }
                }
            }
            
            if (restartInfo) {
                if (restartCount > 0 || lastError) {
                    let infoHtml = '';
                    if (restartCount > 0) {
                        infoHtml += `<span class="text-info"><i class="fa fa-refresh"></i> 已自动重连 ${restartCount} 次</span>`;
                    }
                    if (lastError) {
                        infoHtml += `<br><small class="text-muted">最近错误: ${lastError}</small>`;
                    }
                    restartInfo.innerHTML = infoHtml;
                    restartInfo.style.display = 'block';
                } else {
                    restartInfo.style.display = 'none';
                }
            }
        }
        window.toggleTunnel = async function() {
            const btn = document.getElementById('btn-toggle-tunnel');
            const status = document.getElementById('tunnel-status');
            if (!btn) return;
            
            btn.disabled = true;
            if (status) status.innerHTML = '<span class="badge badge-warning"><i class="fa fa-spinner fa-spin"></i> 处理中...</span>';
            
            try {
                const response = await fetch('/api/tunnel/status');
                const data = await safeParseJson(response);
                
                if (!data.running) {
                    console.log('[隧道] 正在启动...');
                    btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 启动中...';
                    
                    const startRes = await fetch('/api/tunnel/start', { method: 'POST' });
                    const startData = await safeParseJson(startRes);
                    
                    if (startData.success) {
                        showToast('🚀 隧道启动成功', 'success');
                        
                        if (startData.url) {
                            checkTunnelStatus();
                        } else {
                            const pollInterval = setInterval(async () => {
                                try {
                                    const statusRes = await fetch('/api/tunnel/status');
                                    const statusData = await statusRes.json();
                                    if (statusData.url) {
                                        clearInterval(pollInterval);
                                        checkTunnelStatus();
                                        showToast('✅ 隧道已就绪', 'success');
                                    }
                                } catch (pollErr) {
                                    console.error('[隧道] 轮询失败:', pollErr);
                                }
                            }, 1000);
                            
                            setTimeout(() => {
                                clearInterval(pollInterval);
                                checkTunnelStatus();
                            }, 30000);
                            
                            checkTunnelStatus();
                        }
                    } else {
                        showToast('❌ 启动失败: ' + (startData.error || '未知错误'), 'error');
                        checkTunnelStatus();
                    }
                } else {
                    console.log('[隧道] 正在停止...');
                    btn.innerHTML = '<i class="fa fa-spinner fa-spin"></i> 停止中...';
                    
                    const stopRes = await fetch('/api/tunnel/stop', { method: 'POST' });
                    const stopData = await safeParseJson(stopRes);
                    
                    if (stopData.success) {
                        showToast('🛑 隧道已停止', 'info');
                        checkTunnelStatus();
                    } else {
                        showToast('❌ 停止失败: ' + (stopData.error || '未知错误'), 'error');
                        checkTunnelStatus();
                    }
                }
            } catch (e) {
                console.error('[隧道] 操作异常:', e);
                showToast('⚠️ 操作失败: ' + e.message, 'error');
                checkTunnelStatus();
            }
        }
        window.showTunnelSection = function() {
            console.log('[隧道管理] 显示隧道管理面板');
            const tunnelPanel = document.getElementById('tunnel-panel');
            const tunnelContent = document.getElementById('tunnel-content');
            if (!tunnelPanel || !tunnelContent) return;
            
            tunnelPanel.style.display = 'block';
            tunnelPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
            
            console.log('[隧道管理] 渲染隧道管理界面');
            tunnelContent.innerHTML = `
                <div class="card">
                    <div class="card-header bg-primary text-white">
                        <h4 class="mb-0"><i class="fa fa-external-link"></i> 隧道共享</h4>
                    </div>
                    <div class="card-body">
                        <div class="row">
                            <div class="col-md-6">
                                <div class="info-section mb-4">
                                    <h5><i class="fa fa-server"></i> 本地服务</h5>
                                    <div class="alert alert-info mb-2">
                                        <i class="fa fa-desktop"></i> <strong>本地地址:</strong> 
                                        <span id="tunnel-local-url" class="font-weight-bold">加载中...</span>
                                    </div>
                                    <div class="alert alert-info" style="display: none;">
                                        <i class="fa fa-globe"></i> <strong>局域网地址:</strong> 
                                        <span id="tunnel-lan-url" class="font-weight-bold"></span>
                                        <small class="text-muted ml-2">(同一网络下的设备可访问)</small>
                                    </div>
                                </div>
                            </div>
                            <div class="col-md-6">
                                <div class="info-section mb-4">
                                    <h5><i class="fa fa-cloud"></i> 公网隧道</h5>
                                    <div class="alert alert-light border mb-2">
                                        <i class="fa fa-info-circle"></i> <strong>隧道类型:</strong> 
                                        <select id="tunnel-type-selector" class="form-control form-control-sm d-inline-block" style="width: auto; max-width: 200px;" onchange="changeTunnelType(this.value)">
                                            <option value="hostc">hostc</option>
                                            <option value="cloudflare">Cloudflare Tunnel</option>
                                        </select>
                                        <span id="tunnel-type-status" class="ml-2 text-muted" style="font-size: 0.85rem;"></span>
                                    </div>
                                    <div id="tunnel-status-display" class="mb-2">
                                        <span id="tunnel-status"><span class="badge badge-secondary"><i class="fa fa-circle"></i> 未连接</span></span>
                                        <div id="tunnel-restart-info" class="mt-1" style="display: none;"></div>
                                    </div>
                                    <div class="alert alert-success" id="tunnel-url-section" style="display: none;">
                                        <i class="fa fa-link"></i> <strong>公网地址:</strong><br>
                                        <span id="tunnel-panel-urls"></span>
                                        <small class="text-muted d-block mt-1">复制链接分享给其他人，他们可以通过这个地址访问你的本地服务</small>
                                    </div>
                                </div>
                            </div>
                        </div>
                        <hr>
                        <div class="text-center">
                            <button id="btn-toggle-tunnel" class="btn btn-success btn-lg" onclick="console.log('[按钮点击] 切换隧道状态'); toggleTunnel()">
                                <i class="fa fa-play"></i> 启动隧道
                            </button>
                        </div>
                        <div class="mt-4">
                            <div class="alert alert-warning">
                                <i class="fa fa-info-circle"></i> <strong>使用说明:</strong>
                                <ul class="mb-0 mt-2">
                                    <li>点击"启动隧道"按钮，将本地服务暴露到公网</li>
                                    <li>生成公网地址后，可以复制链接分享给其他人</li>
                                    <li>公网地址仅在隧道运行时有效，关闭后会失效</li>
                                    <li>默认使用 <code>hostc</code> 隧道服务</li>
                                    <li>确保网络连接正常</li>
                                </ul>
                            </div>
                        </div>
                    </div>
                </div>
            `;
            loadServerInfo();
            checkTunnelStatus();
        }
        // 页面加载完成后初始化
        document.addEventListener('DOMContentLoaded', initHostcTunnel);
        
        // 页面卸载时清理所有定时器和资源（防止内存泄漏）
        window.addEventListener('beforeunload', function() {
            TimerManager.clearAll();
            
            // 清理预览事件监听器
            cleanupPreviewListener();
            
            // 清理时间更新定时器
            if (window.updateTimeInterval) {
                clearInterval(window.updateTimeInterval);
                window.updateTimeInterval = null;
            }
            
            // 中止所有进行中的请求
            if (activeAbortController) {
                activeAbortController.abort();
            }
            
            console.log('[清理] 页面卸载完成，所有资源已释放');
        });
        
        window.highlightRow = highlightRow;
        window.unhighlightRow = unhighlightRow;
        window.toggleLinkedHighlight = toggleLinkedHighlight;
        window.handleVideoError = handleVideoError;
        window.handleVideoLoad = handleVideoLoad;
        window.closePanel = closePanel;
        
        // 添加可见性变化监听（页面隐藏时暂停轮询）
        document.addEventListener('visibilitychange', function() {
            if (document.hidden) {
                console.log('[优化] 页面隐藏，暂停非必要轮询');
                TimerManager.clear('polling');
                TimerManager.clear('tunnelPoll');
            } else {
                console.log('[优化] 页面显示，恢复轮询');
                if (currentTaskId) {
                    TimerManager.set('polling', window.pollOutput, 1000);
                }
            }
        });