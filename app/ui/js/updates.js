// 控制器卡片展开态记忆：updateBluetoothStatus 每次重绘 controllersGrid(innerHTML 替换)，
// 模板硬编码 collapsed 会把用户刚展开的卡片收起（starting 200ms / not_detected 2s 兜底轮询下尤其明显）。
// 与系统页 _depCardExpanded 同思路，状态提升到模块级，按控制器 MAC 记忆。
const controllerExpandedMacs = new Set();

async function updateBluetoothStatus() {
    let btStatus = null;
    try {
        const status = await fetchBluetoothStatus();
        const data = status.data || {};
        btStatus = data.status;

        const overallDot = document.getElementById('overallStatusDot');
        const overallText = document.getElementById('overallStatusText');
        const installBtn = document.getElementById('installDriverBtn');
        const powerToggle = document.getElementById('powerToggle');
        const powerSwitch = document.getElementById('powerSwitch');
        const discoverableToggle = document.getElementById('discoverableToggle');
        const discoverableSwitch = document.getElementById('discoverableSwitch');
        const controllerInfoInline = document.getElementById('controllerInfoInline');
        const controllersGrid = document.getElementById('controllersGrid');

        if (!overallDot || !overallText) return;

        const statusTexts = {
            'active': '蓝牙就绪',
            'starting': '启动中...',
            'service_running': '服务运行中',
            'hardware_detected': '检测到硬件',
            'not_detected': '未检测到蓝牙',
            'error': '状态异常'
        };

        overallText.textContent = statusTexts[data.status] || '未知状态';

        if (data.status === 'active') {
            overallDot.className = 'status-dot active';
        } else if (data.status === 'starting') {
            overallDot.className = 'status-dot starting';
        } else if (data.status === 'service_running' || data.status === 'hardware_detected') {
            overallDot.className = 'status-dot warning';
        } else if (data.status === 'error') {
            overallDot.className = 'status-dot error';
        } else {
            overallDot.className = 'status-dot';
        }

        if (installBtn) {
            installBtn.style.display = (data.status === 'hardware_detected' || data.status === 'not_detected') ? 'inline-flex' : 'none';
        }

        const scanBtn = document.getElementById('scanBtn');
        if (scanBtn) {
            scanBtn.style.display = (data.status === 'active' || data.status === 'starting' || data.status === 'service_running') ? 'inline-flex' : 'none';
        }

        if (data.controllers && data.controllers.length > 0) {
            // 多适配器（USB/内置）兼容：顶部开关绑定"活动控制器"，优先已上电者，否则取第一个
            const ctrl = data.controllers.find(c => c.powered) || data.controllers[0];
            currentController = ctrl;
            const isPowered = ctrl.powered;
            const isUp = ctrl.status === 'UP';
            const isDiscoverable = ctrl.discoverable;
            const isPairable = ctrl.pairable;

            if (powerToggle && powerSwitch) {
                powerToggle.style.display = 'flex';
                powerSwitch.checked = isPowered;
                powerToggle.classList.toggle('active', isPowered);
                powerSwitch.disabled = false;
            }

            if (discoverableToggle && discoverableSwitch) {
                discoverableToggle.style.display = 'flex';
                discoverableSwitch.checked = isDiscoverable;
                discoverableToggle.classList.toggle('active', isDiscoverable);
                discoverableSwitch.disabled = !isUp || !isPowered;
            }

            const pairableToggle = document.getElementById('pairableToggle');
            const pairableSwitch = document.getElementById('pairableSwitch');
            if (pairableToggle && pairableSwitch) {
                pairableToggle.style.display = 'flex';
                pairableSwitch.checked = isPairable;
                pairableToggle.classList.toggle('active', isPairable);
                pairableSwitch.disabled = !isUp || !isPowered;
            }

            const reconnectToggle = document.getElementById('reconnectToggle');
            const autoReconnectSwitch = document.getElementById('autoReconnectSwitch');
            if (reconnectToggle && autoReconnectSwitch) {
                // 重连开关：无条件显示（独立能力）
                reconnectToggle.style.display = 'flex';
                const isMonitoring = reconnectMonitorData?.monitoring || false;
                autoReconnectSwitch.checked = isMonitoring;
                reconnectToggle.classList.toggle('active', isMonitoring);
                autoReconnectSwitch.disabled = !isPowered;
            }

            // 共享网络开关：无条件显示（独立能力）
            const tetheringToggle = document.getElementById('tetheringToggle');
            if (tetheringToggle) {
                tetheringToggle.style.display = 'flex';
            }

            if (controllerInfoInline) controllerInfoInline.innerHTML = '';

            if (controllersGrid) {
                // 清理已消失控制器的陈旧 key
                const liveMacs = new Set(data.controllers.map(c => c.mac));
                for (const m of controllerExpandedMacs) {
                    if (!liveMacs.has(m)) controllerExpandedMacs.delete(m);
                }
                controllersGrid.innerHTML = data.controllers.map(c => {
                    const cPowered = c.powered;
                    const cDiscoverable = c.discoverable;
                    const isActive = c.mac === ctrl.mac;
                    return `
                    <div class="controller-card ${controllerExpandedMacs.has(c.mac) ? '' : 'collapsed'}" data-ctrl-mac="${escapeAttr(c.mac || '')}">
                        <div class="controller-summary controllerSummary">
                            <div class="controller-summary-left">
                                <div class="status-dot ${cPowered ? 'active' : ''}"></div>
                                <span class="controller-summary-name">${c.alias || c.name || '-'}</span>
                                ${isActive && data.controllers.length > 1 ? '<span class="status-badge connected" style="margin-left:6px">活动</span>' : ''}
                                <span class="controller-summary-sep">·</span>
                                <span class="controller-summary-bus">${c.type ? c.type + ' / ' : ''}${c.bus || '-'}</span>
                                <span class="controller-summary-sep">·</span>
                                <span class="controller-summary-mac">${c.mac || '-'}</span>
                            </div>
                            <svg class="controller-expand-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <polyline points="6 9 12 15 18 9"/>
                            </svg>
                        </div>
                        <div class="controller-detail">
                            <div class="controller-info">
                                <div class="info-item"><span class="info-label">MAC 地址</span><span class="info-value mono">${c.mac || '-'}</span></div>
                                <div class="info-item"><span class="info-label">控制器名称</span><span class="info-value mono">${c.name || '-'}</span></div>
                                <div class="info-item"><span class="info-label">别名</span><span class="info-value">${c.alias || '-'}</span></div>
                                <div class="info-item"><span class="info-label">总线类型</span><span class="info-value">${c.bus || '-'}</span></div>
                                <div class="info-item"><span class="info-label">控制器类型</span><span class="info-value">${c.type || '-'}</span></div>
                                <div class="info-item"><span class="info-label">制造商</span><span class="info-value">${c.manufacturer || '-'}${c.manufacturer_id ? ' (' + c.manufacturer_id + ')' : ''}</span></div>
                                <div class="info-item"><span class="info-label">HCI 版本</span><span class="info-value">${c.hci_version || '-'}${c.hci_revision ? ' ' + c.hci_revision : ''}</span></div>
                                <div class="info-item"><span class="info-label">设备类</span><span class="info-value mono">${c.device_class || '-'}</span></div>
                                <div class="info-item"><span class="info-label">功能特征</span><span class="info-value info-value-xs">${c.features || '-'}</span></div>
                                <div class="info-item"><span class="info-label">数据包类型</span><span class="info-value info-value-xs">${c.packet_types || '-'}</span></div>
                                <div class="info-item"><span class="info-label">链路策略</span><span class="info-value">${c.link_policy || '-'}</span></div>
                                <div class="info-item"><span class="info-label">链路模式</span><span class="info-value">${c.link_mode || '-'}</span></div>
                                <div class="info-item"><span class="info-label">电源</span><span class="info-value ${cPowered ? 'success' : 'warning'}">${cPowered ? '开启' : '关闭'}</span></div>
                                <div class="info-item"><span class="info-label">可发现</span><span class="info-value ${cDiscoverable ? 'success' : ''}">${cDiscoverable ? '是' : '否'}</span></div>
                            </div>
                        </div>
                    </div>
                    `;
                }).join('');
                controllersGrid.querySelectorAll('.controllerSummary').forEach(summaryEl => {
                    summaryEl.addEventListener('click', () => {
                        const cardEl = summaryEl.closest('.controller-card');
                        cardEl.classList.toggle('collapsed');
                        const mac = cardEl.dataset.ctrlMac;
                        if (!mac) return;
                        if (cardEl.classList.contains('collapsed')) controllerExpandedMacs.delete(mac);
                        else controllerExpandedMacs.add(mac);
                    });
                });
            }
        } else {
            currentController = null;
            if (powerToggle) powerToggle.style.display = 'none';
            if (discoverableToggle) discoverableToggle.style.display = 'none';
            const reconnectToggle = document.getElementById('reconnectToggle');
            if (reconnectToggle) reconnectToggle.style.display = 'none';
            const pairableToggleOff = document.getElementById('pairableToggle');
            if (pairableToggleOff) pairableToggleOff.style.display = 'none';
            const tetheringToggleOff = document.getElementById('tetheringToggle');
            if (tetheringToggleOff) tetheringToggleOff.style.display = 'none';
            if (controllerInfoInline) controllerInfoInline.innerHTML = '';

            if (controllersGrid) {
                const usbDevices = data.usb_devices || [];
                if (usbDevices.length > 0) {
                    controllersGrid.innerHTML = usbDevices.map(usb => `
                        <div class="controller-card">
                            <div class="controller-summary">
                                <div class="controller-summary-left">
                                    <div class="status-dot warning"></div>
                                    <span class="controller-summary-name">${usb.name || '蓝牙设备'}</span>
                                    <span class="controller-summary-sep">·</span>
                                    <span class="controller-summary-bus">USB Bus ${usb.bus}</span>
                                    <span class="controller-summary-sep">·</span>
                                    <span class="controller-summary-mac">${usb.id || '-'}</span>
                                </div>
                            </div>
                        </div>
                    `).join('');
                } else {
                    controllersGrid.innerHTML = '<div class="empty-state"><p>未检测到蓝牙控制器</p></div>';
                }
            }

            // 无蓝牙控制器时，之前扫描出的设备卡片已失效，必须清空，
            // 否则界面会残留上一次扫描结果，与"未检测到蓝牙控制器"状态自相矛盾。
            scannedDevices = [];
            const bluetoothDeviceList = document.getElementById('bluetoothDeviceList');
            if (bluetoothDeviceList) {
                bluetoothDeviceList.innerHTML = `
                    <div class="empty-state">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                            <path d="M6.5 6.5l11 11L12 23V1l5.5 5.5-11 11"/>
                        </svg>
                        <p>点击"扫描"查找附近设备</p>
                    </div>
                `;
            }
        }
    } catch (error) {
        const overallText = document.getElementById('overallStatusText');
        const overallDot = document.getElementById('overallStatusDot');
        if (overallText) overallText.textContent = '状态获取失败';
        if (overallDot) overallDot.className = 'status-dot';
    }

    // 蓝牙"启动中"状态的自愈刷新：优先由 RefreshManager 统一处理
    // （后端 EventDetector 1s 检测 bt_status 变化 → SSE bluetooth.changed → 前端刷新）；
    // 但后端快照存在初始化竞态可能漏发事件，故 starting 时额外启动 200ms 兜底轮询，
    // 一旦状态变为非 starting 立即停止，避免界面卡在"启动中"。
    if (btStatus === 'starting') {
        _startBtStartingWatch();
    } else if (btStatus !== null) {
        // 仅在成功获取到状态时才停止（获取失败 btStatus 为 null，保持既有轮询继续重试）
        _stopBtStartingWatch();
    }

    // 蓝牙"未检测到"状态的自愈刷新：硬件热插拔事件可能因后端门控/快照竞态漏发，
    // 导致插上蓝牙后界面仍卡在"未检测到蓝牙"。故 not_detected 时启动 2s 低频兜底轮询，
    // 一旦检测到硬件出现（状态变为非 not_detected）立即停止。
    if (btStatus === 'not_detected') {
        _startBtNotDetectedWatch();
    } else if (btStatus !== null) {
        _stopBtNotDetectedWatch();
    }

    // 蓝牙状态刷新时同步 OBEX 告警条与共享网络状态（均为独立能力，无条件刷新）
    if (typeof loadObexReceiveStatus === 'function') loadObexReceiveStatus();
    if (typeof loadTetheringStatus === 'function') loadTetheringStatus();
}

// 卡片内容签名：djb2 哈希，增量更新时跳过内容未变的卡
function _btCardHtmlSig(html) {
    let h = 5381;
    for (let i = 0; i < html.length; i++) h = ((h << 5) + h + html.charCodeAt(i)) | 0;
    return String(h);
}

// 信号显示平滑：dBm 四舍五入到 5dB 档位，微小波动不触发卡片重绘闪烁
function _smoothRssiDisplay(rssiStr) {
    const s = String(rssiStr || '');
    const m = s.match(/^(-?\d+)(.*)$/);
    if (!m) return s;
    const v = parseInt(m[1], 10);
    if (isNaN(v)) return s;
    return (Math.round(v / 5) * 5) + m[2];
}

// 仅对新卡绑定事件；复用卡保留既有绑定，避免重复触发
function _bindBtCardEvents(scope) {
    scope.querySelectorAll('.btn[data-action], .btn-rename[data-action]').forEach(btn => {
        btn.addEventListener('click', handleDeviceAction);
    });
    scope.querySelectorAll('.bt-profile-select').forEach(sel => {
        _loadBtProfiles(sel);
        sel.addEventListener('change', _handleBtProfileChange);
    });
    scope.querySelectorAll('.bt-mic-toggle').forEach(btn => {
        btn.addEventListener('click', _handleBtMicToggle);
    });
}

async function renderBluetoothDevices(devices, cachedPairedDevices = null) {
    const container = document.getElementById('bluetoothDeviceList');
    if (!container) return;
    scannedDevices = devices || [];

    // 扫描进行中：状态数据照常合并进 scannedDevices(上游已完成)，但不写 DOM，
    // 否则设备列表会覆盖掉扫描动画导致其提前消失。扫描结束后 scanDevices 会
    // 主动调用本函数完成最终渲染。注意：必须在此处(而非刷新器入口)拦截，
    // 以免连带跳过 _mergePairedIntoScanned，造成设备详情字段缺失。
    if (typeof _scanInProgress !== 'undefined' && _scanInProgress) return;

    const pairedDevices = cachedPairedDevices || await getPairedDevices();
    const pairedMap = new Map(pairedDevices.map(d => [d.mac, d]));

    const allDevices = [...pairedDevices];
    for (const d of scannedDevices) {
        if (!pairedMap.has(d.mac)) {
            // 不在权威配对列表中的扫描项：BlueZ 中已连接/已配对设备必然出现在配对列表，
            // 故此类设备的陈旧 connected/paired 真值已失效，强制归一为未连接未配对，
            // 避免断开后未重扫时残留"已连接"误显示。
            allDevices.push({ ...d, connected: false, paired: false });
        }
    }

    if (allDevices.length === 0) {
        container.innerHTML = `
            <div class="empty-state">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M6.5 6.5l11 11L12 23V1l5.5 5.5-11 11"/>
                </svg>
                <p>点击"扫描"查找附近设备</p>
            </div>
        `;
        return;
    }

    // 逐卡增量更新：内容未变的卡复用现有 DOM（音频模式下拉/展开态/事件绑定全保留），
    // 避免 SSE 信号刷新触发全量重建，打断用户正在进行的音频模式选择
    // 清除非卡片残留(扫描/配对动画、空状态提示)：原全量 innerHTML 隐式完成，增量路径须显式清理
    container.querySelectorAll(':scope > :not(.device-card)').forEach(el => el.remove());
    const existingCards = new Map();
    container.querySelectorAll('.device-card[data-mac]').forEach(card => {
        existingCards.set(card.dataset.mac, card);
    });

    const seenMacs = new Set();
    const freshCards = [];
    for (const device of allDevices) {
        const pairedInfo = pairedMap.get(device.mac);

        device._isPaired = !!pairedInfo || device.paired === true;
        device._isConnected = pairedInfo?.connected === true || device.connected === true;
        device._deviceType = device.type || pairedInfo?.type || pairedInfo?.icon || '';
        device._vendor = pairedInfo?.vendor || '';
        device._battery = pairedInfo?.battery || '';
        device._rssi = (() => {
            const pr = pairedInfo?.rssi || '';
            const dr = device.rssi != null ? (typeof device.rssi === 'number' ? device.rssi + ' dBm' : String(device.rssi)) : '';

            if (!pr && !dr) return '';
            if (!pr) return dr;
            if (!dr) return pr;

            const drVal = parseInt(dr);
            const prVal = parseInt(pr);
            if (isNaN(drVal)) return pr;
            if (isNaN(prVal)) return dr;
            return drVal >= prVal ? dr : pr;
        })();
        device._rssi = _smoothRssiDisplay(device._rssi);
        device._txPower = pairedInfo?.tx_power || '';
        device._servicesResolved = pairedInfo?.services_resolved || false;
        device._modalias = pairedInfo?.modalias || '';
        device._uuid = pairedInfo?.uuid || [];
        device._deviceClass = pairedInfo?.device_class || '';
        device._adapterPath = pairedInfo?.adapter_path || '';
        device._icon = pairedInfo?.icon || '';
        device._appearance = pairedInfo?.appearance || '';
        device._addressType = pairedInfo?.address_type || '';
        device._manufacturerId = pairedInfo?.manufacturer_id || '';
        device._btAudioRole = pairedInfo?.bt_audio_role || device.bt_audio_role || '';
        device._isAudio = (pairedInfo?.is_audio === true) || (device.is_audio === true);

        let displayName = (pairedInfo?.alias || '') || (device.name || '未知设备').trim();
        if (displayName.startsWith('Device ') || displayName.startsWith('Controller ')) {
            const macInName = displayName.match(/([0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2})/);
            if (macInName) {
                displayName = displayName.replace(macInName[0], '').replace(/^(Device|Controller)\s*/, '').trim();
                displayName = displayName.replace(/\s*(Discovering|Connected|Paired|Bonded).*$/i, '').trim();
            }
        }
        if (!displayName || displayName.length < 2) displayName = '未知蓝牙设备';
        device._displayName = displayName;

        const html = renderDeviceCard('bluetooth', device);
        seenMacs.add(device.mac);
        const old = existingCards.get(device.mac);
        if (old) {
            const sig = _btCardHtmlSig(html);
            if (old.dataset.sig === sig) continue;
            const tmp = document.createElement('div');
            tmp.innerHTML = html;
            const newCard = tmp.firstElementChild;
            newCard.dataset.sig = sig;
            old.replaceWith(newCard);
            _bindBtCardEvents(newCard);
        } else {
            freshCards.push({ mac: device.mac, html });
        }
    }

    // 移除已消失设备的卡片
    existingCards.forEach((card, mac) => {
        if (!seenMacs.has(mac)) card.remove();
    });

    // 追加新发现的设备卡（新设备恒在配对列表之后，追加到末尾即为目标顺序）
    if (freshCards.length) {
        const frag = document.createDocumentFragment();
        freshCards.forEach(c => {
            const tmp = document.createElement('div');
            tmp.innerHTML = c.html;
            const card = tmp.firstElementChild;
            card.dataset.sig = _btCardHtmlSig(c.html);
            _bindBtCardEvents(card);
            frag.appendChild(card);
        });
        container.appendChild(frag);
    }

    _applyDeviceCardCollapse(container);

    // SSE 事件触发全量重渲染后，恢复正在 loading 的设备按钮状态，
    // 避免用户看到按钮恢复可点击后重复点击，导致后端 per-MAC 锁阻塞卡死
    if (_loadingDeviceMac) {
        setDeviceLoading(_loadingDeviceMac, true, _loadingDeviceLabel);
    }
}

function _buildPwMacs(devices) {
    const pwMacs = new Set();
    // 优先信任后端给出的 mac 字段(0.41 起 sink 也带 mac)；节点名正则仅作兜底
    const addMac = (raw) => {
        const m = String(raw || '').trim().toUpperCase().replace(/-/g, ':');
        if (/^([0-9A-F]{2}:){5}[0-9A-F]{2}$/.test(m)) pwMacs.add(m);
    };
    for (const d of devices) {
        addMac(d.mac);
        const macMatch = (d.name || '').match(/([0-9a-fA-F]{2})[:_]?([0-9a-fA-F]{2})[:_]?([0-9a-fA-F]{2})[:_]?([0-9a-fA-F]{2})[:_]?([0-9a-fA-F]{2})[:_]?([0-9a-fA-F]{2})/);
        if (macMatch) {
            pwMacs.add(macMatch.slice(1).join(':').toUpperCase());
        }
    }
    return pwMacs;
}

async function renderAudioDevices(forceScan = false) {
    const container = document.getElementById('audioDeviceList');
    if (!container) return;

    const audioResult = forceScan ? await scanAudioDevices() : await getAudioDevices();
    const audioDevices = audioResult.devices || [];
    let defaultSink = audioResult.default || '';
    let defaultSource = audioResult.default_source || '';

    const pwMacs = _buildPwMacs(audioDevices);

    const allAudioDevices = await _supplementBtAudioDevices(audioDevices, pwMacs);
    if (allAudioDevices.length === 0) {
        const errorMsg = audioResult.error || '';
        container.innerHTML = `
            <div class="empty-state">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/>
                    <path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>
                </svg>
                <p>暂无音频设备</p>
                <p class="empty-state-sub">${errorMsg ? errorMsg : '正在检索蓝牙设备…'}</p>
            </div>
        `;
        return;
    }

    _renderAudioList(container, allAudioDevices, defaultSink, defaultSource);
}

async function _supplementBtAudioDevices(audioDevices, pwMacs) {
    try {
        const pairedDevices = await getPairedDevices();
        const isAudioDevice = (d) => {
            if (d.is_audio === true) return true;
            const t = (d.type || d.icon || d.name || '').toLowerCase();
            return t.includes('audio') || t.includes('headset') || t.includes('speaker') || t.includes('headphone') || t.includes('sound');
        };

        const connectedBtAudio = pairedDevices.filter(d => d.connected && isAudioDevice(d));

        const allAudioDevices = [...audioDevices];
        const pwNames = new Set(audioDevices.map(d => d.name.toLowerCase()));
        // 真实卡的 friendly_name(节点描述=蓝牙别名)：节点名不含 MAC 时仍能按别名去重
        const pwFriendlyNames = new Set(
            audioDevices.map(d => (d.friendly_name || '').toLowerCase()).filter(Boolean)
        );

        for (const bt of connectedBtAudio) {
            const btMac = (bt.mac || '').toUpperCase();
            // PipeWire 已接管(后端已给出该设备节点)：不再生成占位卡。
            // 旧逻辑仅按 node.name 正则提取 MAC，sink 设备缺 mac 字段时一旦
            // 提取失败就会把"已接管"的音箱错判为"未接管"，与真实卡重复显示。
            if (btMac && pwMacs.has(btMac)) continue;
            const btName = (bt.alias || bt.name || '').toLowerCase();
            if (!pwNames.has(btName) && !pwFriendlyNames.has(btName)) {
                const isSource = bt.bt_audio_role === 'source';
                // 该设备已在 BlueZ 层连接，但 PipeWire 尚未建立 bluez_output/bluez_source/bluez_input 节点。
                // sink 设备可由本机重新拉起 A2DP；source 设备(手机)必须由手机端开始播放后才创建
                // bluez_source / bluez_input 节点，不能显示"激活设备"误导用户反复点击。
                allAudioDevices.push({
                    name: bt.alias || bt.name,
                    friendly_name: bt.alias || bt.name,
                    state: isSource ? '已连接(等待手机播放)' : '已连接(等待音频接管)',
                    isBluetooth: true,
                    mac: bt.mac,
                    connected: true,
                    audio_type: 'bluetooth',
                    bt_type: bt.type || bt.icon || '',
                    role: isSource ? 'source' : (bt.bt_audio_role || 'sink'),
                    needs_activate: !isSource,
                    waiting_source: isSource,
                    // 占位卡也带上 BlueZ 侧硬件信息：未接管不等于"零信息"，
                    // 厂商/电量/地址与蓝牙页一致，避免看起来像信息丢失
                    vendor: bt.vendor || '',
                    battery: bt.battery || '',
                    extended: {
                        'device.form_factor': bt.icon || bt.type || '',
                        'api.bluez5.address': bt.mac || ''
                    }
                });
                pwNames.add(btName);
            }
        }
        return allAudioDevices;
    } catch (e) {
        return audioDevices;
    }
}

function _renderAudioList(container, allAudioDevices, defaultSink, defaultSource) {
    const visibleDevices = allAudioDevices;

    const existingCards = new Map();
    container.querySelectorAll('.device-card[data-device]').forEach(card => {
        existingCards.set(card.dataset.device, card);
    });

    const fragment = document.createDocumentFragment();
    const freshCards = [];
    for (const device of visibleDevices) {
        // 直接信任后端按 role 精确计算的 is_default(sink 比对 defaultSink、source 比对 defaultSource)。
        // 不再用 device.name===defaultSink||===defaultSource 二次判定:否则 source 的默认名可能
        // 与某个 sink 交叉命中,导致同时出现两个"默认"且取消默认按钮错乱。
        // 前端补充的蓝牙设备(无 is_default 字段)用名称兜底判定。
        const isDefault = device.is_default === true
            || (device.is_default === undefined
                && (device.name === defaultSink || device.name === defaultSource));
        const html = renderDeviceCard('audio', device, { isDefault });
        const signature = _btCardHtmlSig(html);
        const existing = existingCards.get(device.name);

        if (existing && existing.dataset.sig === signature) {
            existingCards.delete(device.name);
            fragment.appendChild(existing);
            continue;
        }

        const template = document.createElement('template');
        template.innerHTML = html;
        const card = template.content.firstElementChild;
        if (!card) continue;
        card.dataset.sig = signature;
        freshCards.push(card);
        fragment.appendChild(card);
    }

    container.replaceChildren(fragment);
    freshCards.forEach(card => _bindAudioActions(card, false));
    _applyDeviceCardCollapse(container);
}

function _bindAudioActions(container, applyCollapse = true) {
    container.querySelectorAll('.btn[data-action]').forEach(btn => {
        btn.addEventListener('click', async (e) => {
            if (isLoading) return;
            const action = e.currentTarget.dataset.action;
            if (action === 'activateDevice') {
                // 蓝牙占位卡带 mac：后端据此走 activate_bluez_sink 重新拉起 A2DP
                await activateAudioDevice(e.currentTarget.dataset.device, e.currentTarget.dataset.mac);
            } else if (action === 'setDefault') {
                await setDefaultDevice(e.currentTarget.dataset.device);
            } else if (action === 'playDing' || action === 'testSound') {
                const dev = e.currentTarget.dataset.device;
                if (_channelTestStop[dev] === false) {
                    _channelTestStop[dev] = true;
                } else {
                    let chData = [];
                    try { chData = JSON.parse(decodeURIComponent(e.currentTarget.dataset.channels || '[]')); } catch (_) {}
                    await playTestSound(dev, chData);
                }
            } else if (action === 'toggleRecord') {
                await toggleRecordDevice(e.currentTarget.dataset.device);
            } else if (action === 'disconnectBtAudio') {
                const mac = e.currentTarget.dataset.mac;
                await disconnectDevice(mac);  
            }
        });
    });

    container.querySelectorAll('.mute-btn[data-action="toggleMute"]').forEach(btn => {
        btn.addEventListener('click', async (e) => {
            if (isLoading) return;
            await toggleMute(e.currentTarget.dataset.device);
        });
    });

    container.querySelectorAll('.volume-slider').forEach(slider => {
        const updateText = () => {
            const textEl = slider.parentElement.querySelector('.volume-text');
            if (textEl) {
                textEl.textContent = `${slider.value}%`;
                textEl.classList.remove('muted-text');
            }
        };
        slider.addEventListener('input', () => {
            // 拖动期间记录目标音量，防止 SSE 推送覆盖正在拖动的滑块
            _markDeviceAdjusting(slider.dataset.device, { opType: 'volume', targetVolume: parseInt(slider.value) });
            updateText();
        });
        slider.addEventListener('change', (e) => {
            if (isLoading) return;
            const device = e.currentTarget.dataset.device;
            const volume = parseInt(e.currentTarget.value);
            // 去抖：快速拖动/连点会连续触发 change，合并为最后一次写入，
            // 避免多次异步 setVolume 竞争导致最终生效值与目标不一致（跳变）。
            if (_volumeTimers[device]) clearTimeout(_volumeTimers[device]);
            _markDeviceAdjusting(device, { opType: 'volume', targetVolume: volume });
            _volumeTimers[device] = setTimeout(() => {
                delete _volumeTimers[device];
                setVolume(device, volume);
            }, 120);
        });
    });

    container.querySelectorAll('.channel-volume-slider').forEach(slider => {
        const updateText = () => {
            const textEl = slider.parentElement.querySelector('.channel-vol-text');
            if (textEl) textEl.textContent = `${slider.value}%`;
        };
        slider.addEventListener('input', updateText);
        slider.addEventListener('change', async (e) => {
            if (isLoading) return;
            const device = e.currentTarget.dataset.device;
            const channel = parseInt(e.currentTarget.dataset.channel);
            const volume = parseInt(e.currentTarget.value);
            try {
                const result = await apiCall('/api/audio/volume/channel', {
                    method: 'POST',
                    body: JSON.stringify({ device, channel, volume })
                });
                
                const card = e.currentTarget.closest('.device-card');
                if (card && result.data) {
                    const chEl = card.querySelector('.channel-volumes');
                    if (chEl) {
                        
                        const sliders = card.querySelectorAll('.channel-volume-slider');
                        const labels = card.querySelectorAll('.channel-vol-text');
                        const parts = [];
                        sliders.forEach((s, i) => {
                            const chLabel = s.parentElement.querySelector('.channel-label');
                            parts.push(`${chLabel?.textContent || 'CH' + i}: ${s.value}%`);
                        });
                        chEl.textContent = parts.join(' / ');
                    }
                }
            } catch (error) {
                showToast('设置声道音量失败: ' + error.message, 'error');
            }
        });
    });

    container.querySelectorAll('.balance-slider').forEach(slider => {
        const updateBalanceText = () => {
            const val = parseInt(slider.value);
            const labelEl = slider.parentElement.querySelector('.balance-value');
            if (labelEl) {
                const absVal = Math.abs(val);
                const side = val < 0 ? 'L' : val > 0 ? 'R' : '';
                labelEl.textContent = side ? `${side} ${absVal}%` : '0';
            }
        };
        slider.addEventListener('input', updateBalanceText);
        slider.addEventListener('change', async (e) => {
            if (isLoading) return;
            await setBalance(e.currentTarget.dataset.device, parseInt(e.currentTarget.value));
        });
    });

    container.querySelectorAll('.audio-port-select').forEach(sel => {
        sel.addEventListener('change', async (e) => {
            const device = e.target.dataset.device;
            const route = e.target.value;
            sel.disabled = true;
            try {
                await apiCall('/api/audio/route', {
                    method: 'POST',
                    body: JSON.stringify({ device, route })
                });
                showToast('端口已切换', 'success');
            } catch (err) {
                showToast('端口切换失败: ' + err.message, 'error');
            } finally {
                sel.disabled = false;
            }
        });
    });

    container.querySelectorAll('.audio-profile-select').forEach(sel => {
        sel.addEventListener('change', async (e) => {
            const device = e.target.dataset.device;
            const profile = e.target.value;
            if (!profile) return;
            sel.disabled = true;
            try {
                await apiCall('/api/audio/profile', {
                    method: 'POST',
                    body: JSON.stringify({ device, profile })
                });
                showToast('Profile 已切换', 'success');
            } catch (err) {
                showToast('Profile 切换失败: ' + err.message, 'error');
            } finally {
                sel.disabled = false;
            }
        });
    });
    if (applyCollapse) _applyDeviceCardCollapse(container);

    // SSE 事件触发全量重渲染后，恢复正在 loading 的设备按钮状态，
    // 避免用户看到按钮恢复可点击后重复点击，导致后端 per-MAC 锁阻塞卡死
    if (_loadingDeviceMac) {
        setDeviceLoading(_loadingDeviceMac, true, _loadingDeviceLabel);
    }
}

function switchTab(tabName) {
    currentTab = tabName;

    // UI 切换
    document.querySelectorAll('.tab-item').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.tab === tabName);
    });
    document.querySelectorAll('.tab-panel').forEach(panel => {
        panel.classList.toggle('active', panel.id === `${tabName}Tab`);
    });

    // 页面特定的非刷新逻辑（刷新统一由 onTabSwitch 处理）
    if (tabName === 'bluetooth') {
        if (scannedDevices.length === 0) loadInitialDevices();
    }

    // 统一刷新：切换页面时始终刷新当前页面数据
    RefreshManager.onTabSwitch(tabName);
}

let sse = null;
let sseErrorCount = 0;
let sseFallbackTimers = {};
const SSE_MAX_ERRORS = 5;
// SSE 断开降级为轮询后，周期性尝试重连 SSE，恢复后自动停轮询（避免永久退化为轮询）。
let _sseReconnectTimer = null;
const SSE_RECONNECT_INTERVAL = 15000;

// 统一刷新管理器：脏标记 + 防抖，统一 SSE 事件与 fallback 轮询的刷新入口。
const RefreshManager = {
    FALLBACK_INTERVAL: 1000, // SSE 断线兜底轮询间隔（ms）：1s 足够保持状态新鲜，避免 200ms 高频请求/重绘
    DEBOUNCE_DELAY: 100,    // SSE 事件到达后的防抖延迟（ms）
    _dirty: {},           // 脏标记：各页面是否有未刷新的数据变化
    _debounceTimers: {},  // 防抖定时器
    _fallbackBusy: false, // 兜底轮询防重入标记
    _debounceFirstTs: {}, // 各页面本轮防抖的首个事件时间戳（用于最大等待封顶）
    MAX_DEBOUNCE_WAIT: 600, // 防抖最大等待（ms）：事件持续高频到达时，超过此时长强制刷新一次，防止防抖被无限重置而饿死

    // 各页面刷新函数（SSE 事件和 fallback 共用，确保刷新内容一致）
    _refreshers: {
        audio: async (payload) => {
            if (payload && payload.devices) {
                _applyAudioPayload(payload.devices);
            } else {
                // 兜底全量刷新：拉取完整列表后增量更新 UI（避免重渲染以保护滑块状态）
                const audioResult = await getAudioDevices();
                const devices = audioResult.devices || [];
                await _updateAudioDevicesInPlace(devices, audioResult);
            }
            // 录音状态(按钮回显/时长)与文件列表随页面刷新同步
            await refreshRecordingState();
            await loadRecordings();
        },
        bluetooth: async () => {
            await updateBluetoothStatus();
            try {
                const pairedDevices = await getPairedDevices();
                _mergePairedIntoScanned(pairedDevices);
                await renderBluetoothDevices(scannedDevices, pairedDevices);
            } catch (e) { console.warn('bt refresh error:', e); }
            await Promise.allSettled([refreshTransferList(), pollReconnectStatus()]);
        },
        video: async () => { await renderVideoDevices(); },
        system: async () => {
            const data = await fetchSystemOverview();
            if (data) renderSystemOverview(data);
        },
    },

    // SSE 事件到达：任意页面（含隐藏页）都防抖刷新自身数据，
    // 确保"后端有事件前端必显示"，切回时无需等待即为最新，延迟 = 后端节流 + 防抖 < 1s。
    // 容器始终存在于 DOM（仅 .active 切换显隐），各 refresher 均有容器空守卫，隐藏页刷新安全。
    onEvent(tab, payload) {
        this._dirty[tab] = false;
        this._debounce(tab, payload);
    },

    // 切换页面时：始终刷新当前页面数据（确保数据最新）
    onTabSwitch(tab) {
        this._dirty[tab] = false;
        const refresher = this._refreshers[tab];
        if (refresher) {
            try { refresher(); } catch (e) { console.warn(`tab switch refresh [${tab}] error:`, e); }
        }
    },

    // 防抖刷新：SSE 事件到达后统一延迟合并刷新（合并短时间内多次同类事件）
    // 不区分是否当前页：隐藏页也刷新，保证切回即最新
    _debounce(tab, payload) {
        clearTimeout(this._debounceTimers[tab]);
        // 记录本轮首个事件时间戳：若后续同类事件持续到达不断重置定时器，
        // 一旦累计等待超过 MAX_DEBOUNCE_WAIT 则立即刷新，避免防抖被无限重置而永不执行。
        const now = Date.now();
        if (!this._debounceFirstTs[tab]) this._debounceFirstTs[tab] = now;
        const _run = () => {
            clearTimeout(this._debounceTimers[tab]);
            this._debounceTimers[tab] = null;
            this._debounceFirstTs[tab] = 0;
            this._dirty[tab] = false;
            const refresher = this._refreshers[tab];
            if (refresher) {
                try { refresher(payload); } catch (e) { console.warn(`refresh [${tab}] error:`, e); }
            }
        };
        if (now - this._debounceFirstTs[tab] >= this.MAX_DEBOUNCE_WAIT) {
            _run();
            return;
        }
        this._debounceTimers[tab] = setTimeout(_run, this.DEBOUNCE_DELAY);
    },

    // SSE 断开时的统一兜底轮询：200ms 刷新当前可见页面。
    // 防重入守卫 _fallbackBusy：上一轮刷新（含多个异步 HTTP 请求）未完成则跳过本轮，
    // 避免 200ms 间隔下请求堆积雪崩。
    startFallback() {
        if (sseFallbackTimers._active) return;
        sseFallbackTimers._active = true;
        this._fallbackBusy = false;
        sseFallbackTimers._main = setInterval(() => {
            if (this._fallbackBusy) return;
            const refresher = this._refreshers[currentTab];
            if (!refresher) return;
            this._fallbackBusy = true;
            Promise.resolve()
                .then(() => refresher())
                .catch(e => console.warn(`fallback refresh [${currentTab}] error:`, e))
                .finally(() => { this._fallbackBusy = false; });
        }, RefreshManager.FALLBACK_INTERVAL);
    },

    stopFallback() {
        Object.keys(sseFallbackTimers).forEach(k => {
            if (k !== '_active') clearInterval(sseFallbackTimers[k]);
        });
        sseFallbackTimers = {};
    }
};

function _scheduleSSEReconnect() {
    if (_sseReconnectTimer) return;
    _sseReconnectTimer = setInterval(() => {
        // 已有可用 SSE 则停止重连
        if (sse) {
            clearInterval(_sseReconnectTimer);
            _sseReconnectTimer = null;
            return;
        }
        initSSE();
    }, SSE_RECONNECT_INTERVAL);
}

function initSSE() {
    // 复用前先清理旧连接，避免重连时残留多个 EventSource
    if (sse) {
        try { sse.close(); } catch (e) { /* ignore */ }
        sse = null;
    }
    try {
        sse = new EventSource(`${API_BASE}/api/events`);

        sse.onopen = () => {
            sseErrorCount = 0;
            if (_sseReconnectTimer) {
                clearInterval(_sseReconnectTimer);
                _sseReconnectTimer = null;
            }
            RefreshManager.stopFallback();
            // SSE 建立(含断线重连成功)后主动全量刷新一次：后端快照差分推送存在首连竞态——
            // 若客户端 onopen 晚于后端首轮 publish，会错过该事件而停在过期首帧(如系统页 wireplumber/蓝牙音频)。
            // 此处对四个页面各触发一次刷新,彻底消除首连/重连竞态,与冷启动重拉互为兜底。
            ['audio', 'bluetooth', 'video', 'system'].forEach(tab => {
                try { RefreshManager.onEvent(tab); } catch (e) { /* ignore */ }
            });
        };

        sse.addEventListener('audio.changed', (e) => {
            let payload = null;
            try {
                const parsed = JSON.parse(e.data || '{}');
                if (parsed && parsed.data && Array.isArray(parsed.data.devices)) {
                    payload = parsed.data;
                }
            } catch (err) { /* 解析失败按兜底处理 */ }
            RefreshManager.onEvent('audio', payload);
            // 系统概览聚合了音频设备数/默认设备等跨域统计，需联动刷新
            RefreshManager.onEvent('system');
        });

        sse.addEventListener('bluetooth.changed', () => {
            RefreshManager.onEvent('bluetooth');
            // 系统概览含"已连接蓝牙"统计与重连指示，需联动刷新
            RefreshManager.onEvent('system');
        });

        sse.addEventListener('filetransfer.changed', () => {
            // 文件传输与蓝牙共用页面，标记蓝牙页面脏
            RefreshManager.onEvent('bluetooth');
        });

        sse.addEventListener('video.changed', () => {
            RefreshManager.onEvent('video');
            // 系统概览含视频设备数/默认设备统计，需联动刷新
            RefreshManager.onEvent('system');
        });

        sse.addEventListener('system.changed', () => {
            RefreshManager.onEvent('system');
        });

        sse.onerror = () => {
            sseErrorCount++;
            // SSE 一旦中断（含浏览器自动重连期间），立即启用兜底轮询保底刷新，
            // 避免网关下 SSE 连上却不稳定/无事件时，界面长时间不刷新（onopen 成功会自动停轮询）。
            RefreshManager.startFallback();
            if (sseErrorCount >= SSE_MAX_ERRORS) {
                if (sse) sse.close();
                sse = null;
                _scheduleSSEReconnect();
            }
        };
    } catch (e) {
        RefreshManager.startFallback();
        _scheduleSSEReconnect();
    }
}

// 应用 pw-mon 实时 payload：仅更新 payload 中涉及的设备
function _applyAudioPayload(devices) {
    if (!Array.isArray(devices)) return;
    // 设备移除（如蓝牙断开）：增量原地删卡易残漏，统一触发全量重绘彻底清除残留卡片
    if (devices.some(d => d && d.removed)) {
        renderAudioDevices();
        return;
    }
    devices.forEach(d => {
        if (!d || !d.name) return;
        const card = document.querySelector(`.device-card[data-device="${CSS.escape(d.name)}"]`);
        if (!card) {
            // 卡片不存在（可能是新设备），触发一次全量刷新
            renderAudioDevices();
            return;
        }
        // 状态锁：匹配成功或未锁定才应用实际值；仍在调整中则跳过覆盖。
        let canApply = true;
        if (_isDeviceAdjusting(d.name)) {
            const completed = _tryCompleteAdjusting(d.name, d);
            canApply = completed || !_isDeviceAdjusting(d.name);
        }
        if (!canApply) {
            // 仍在调整中，仅更新非锁定字段（如 channel display）
            if (d.channels && d.channels.length) {
                const chEl = card.querySelector('.channel-volumes');
                if (chEl) {
                    chEl.textContent = d.channels.map((v, i) => `CH${i}: ${v}%`).join(' / ');
                }
            }
            return;
        }
        // 已释放锁或未锁定：应用实际值
        const slider = card.querySelector('.volume-slider');
        if (slider && document.activeElement !== slider) {
            slider.max = 100;
            if (typeof d.volume === 'number') {
                slider.value = Math.min(d.volume, 100);
            }
        }
        const volText = card.querySelector('.volume-text');
        if (typeof d.muted === 'boolean') {
            const muteBtn = card.querySelector('.mute-btn');
            if (muteBtn) muteBtn.classList.toggle('muted', d.muted);
            if (volText) {
                if (d.muted) {
                    volText.textContent = '静音';
                    volText.classList.add('muted-text');
                } else {
                    volText.classList.remove('muted-text');
                    if (typeof d.volume === 'number') {
                        volText.textContent = `${Math.min(d.volume, 100)}%`;
                    }
                }
            }
        } else if (volText && !volText.classList.contains('muted-text') && typeof d.volume === 'number') {
            volText.textContent = `${Math.min(d.volume, 100)}%`;
        }
        if (d.channels && d.channels.length) {
            const chEl = card.querySelector('.channel-volumes');
            if (chEl) {
                // payload 中 channels 是数字数组（各声道音量百分比）
                chEl.textContent = d.channels.map((v, i) => `CH${i}: ${v}%`).join(' / ');
            }
        }
    });
}

async function _updateAudioDevicesInPlace(devices, audioResult) {
    const defaultName = audioResult.default || '';
    const defaultSourceName = audioResult.default_source || '';
    // 兜底：比对后端 pw 设备集合与当前 DOM 卡片集合，不一致则全量重绘清残留。
    // 注意：真实蓝牙节点卡(bluez_output.*)同样带 bluetooth-audio 类，不能按类名排除，
    // 旧写法把真实蓝牙卡全部排除后与后端全集比长度，只要存在蓝牙设备就恒 mismatch，
    // 差分刷新退化为每次全量重绘；补充卡(仅 alias 无节点名)单独识别并独立核对。
    const backendNames = new Set(devices.map(d => d.name));
    const allCards = Array.from(
        document.querySelectorAll('#audioDeviceList .device-card[data-device]')
    );
    const isSupplementCard = (card) => {
        const devName = String(card.getAttribute('data-device') || '').toLowerCase();
        // 真实蓝牙节点卡的 data-device 恒为 bluez_output/bluez_source/bluez_input 前缀
        return card.classList.contains('bluetooth-audio') && !!card.getAttribute('data-mac')
            && !devName.startsWith('bluez_');
    };
    const domNames = new Set(allCards.map(c => String(c.getAttribute('data-device') || '')));
    let mismatch = allCards.length === 0 && devices.length > 0;
    if (!mismatch) {
        // 后端新增节点(如蓝牙被接管后出现 bluez_output)：DOM 缺卡则全量重绘
        for (const d of devices) {
            if (!domNames.has(d.name)) { mismatch = true; break; }
        }
    }
    if (!mismatch && devices.length > 0) {
        // 后端已移除的节点：DOM 中存在对应的真实卡则全量重绘清残留
        // (devices 为空的瞬时失败不触发，避免 pw-dump 抖动把整页刷成占位卡)
        for (const card of allCards) {
            if (isSupplementCard(card)) continue;
            if (!backendNames.has(String(card.getAttribute('data-device') || ''))) { mismatch = true; break; }
        }
    }
    // 蓝牙音频补充卡核对：补充卡由已连接蓝牙音频派生，设备断开后 PipeWire 集合可能不变
    // (mismatch=false)，导致断开的蓝牙音频卡残留。故单独核对 DOM 中的蓝牙补充卡是否
    // 仍对应当前已连接的蓝牙音频设备，不一致则触发全量重绘由 _supplementBtAudioDevices 重建。
    if (!mismatch) {
        const btCards = allCards.filter(isSupplementCard);
        if (btCards.length > 0) {
            try {
                const paired = await getPairedDevices();
                const connectedBtMacs = new Set(
                    paired.filter(d => d.connected).map(d => (d.mac || '').toUpperCase())
                );
                // PipeWire 已接管的设备集合：占位卡对应的设备一旦出现真实节点卡，
                // 占位卡必须撤下(否则与真实卡并存形成"错乱"的双卡)
                const takenOverMacs = _buildPwMacs(devices);
                for (const card of btCards) {
                    const mac = (card.getAttribute('data-mac') || '').toUpperCase();
                    if (!mac) continue;
                    if (!connectedBtMacs.has(mac) || takenOverMacs.has(mac)) { mismatch = true; break; }
                }
            } catch (e) { /* 拉取失败时不误判，交由后续刷新处理 */ }
        }
    }
    if (mismatch) {
        renderAudioDevices();
        return;
    }
    devices.forEach(d => {
        const card = document.querySelector(`.device-card[data-device="${CSS.escape(d.name)}"]`);
        if (!card) return;
        // 状态锁：兜底全量刷新同样走状态匹配，channels 对象数组转数字数组
        const matchPayload = {
            volume: typeof d.volume === 'number' ? d.volume : undefined,
            muted: typeof d.muted === 'boolean' ? d.muted : undefined,
            channels: Array.isArray(d.channels) ? d.channels.map(c => c.effective_volume ?? c.volume) : undefined,
        };
        let canApply = true;
        if (_isDeviceAdjusting(d.name)) {
            const completed = _tryCompleteAdjusting(d.name, matchPayload);
            canApply = completed || !_isDeviceAdjusting(d.name);
        }
        // 非锁定字段（默认标记、平衡滑块）始终更新，不受音量锁影响
        // 默认状态同步：初次渲染时非默认卡片不生成 .default-badge，"设为默认"按钮由
        // isDefault 控制。差分刷新必须完整同步默认徽章与按钮，否则切换默认设备后
        // 旧设备按钮不复现、新设备标签/按钮不更新（表现为"没取消默认、未显示默认标签"）。
        const isSource = d.role === 'source';
        // 优先信任后端按 role 精确计算的 is_default,名称比对仅作兜底(与全量渲染判定保持一致,
        // 避免 sink/source 默认名交叉命中导致多个卡片同时显示默认)。
        const isDefault = d.is_default === true
            || (d.is_default === undefined
                && (isSource ? (d.name === defaultSourceName) : (d.name === defaultName)));
        // 1) 默认徽章（不存在则按需创建/移除）
        let defaultBadge = card.querySelector('.default-badge');
        if (isDefault) {
            if (!defaultBadge) {
                const header = card.querySelector('.device-header');
                if (header) {
                    defaultBadge = document.createElement('span');
                    defaultBadge.className = 'status-badge connected default-badge';
                    const info = header.querySelector('.device-info');
                    if (info && info.nextSibling) header.insertBefore(defaultBadge, info.nextSibling);
                    else header.appendChild(defaultBadge);
                }
            }
            if (defaultBadge) {
                defaultBadge.textContent = isSource ? '默认输入' : '默认输出';
                defaultBadge.style.display = '';
            }
        } else if (defaultBadge) {
            defaultBadge.style.display = 'none';
        }
        // 2) "设为默认"按钮：仅在非默认且非待激活时存在
        const actions = card.querySelector('.device-actions');
        if (actions) {
            let setBtn = actions.querySelector('[data-action="setDefault"]');
            const needsActivate = !!card.querySelector('[data-action="activateDevice"]');
            if (isDefault || needsActivate) {
                if (setBtn) setBtn.remove();
            } else if (!setBtn) {
                setBtn = document.createElement('button');
                setBtn.className = 'btn btn-secondary';
         setBtn.setAttribute('data-action', 'setDefault');
                setBtn.setAttribute('data-device', d.name);
                setBtn.textContent = '设为默认';
                actions.insertBefore(setBtn, actions.firstChild);
                // 动态新建的按钮需单独绑定点击（_bindAudioActions 仅在整卡渲染时执行）
                setBtn.addEventListener('click', async (e) => {
                    if (isLoading) return;
                    await setDefaultDevice(e.currentTarget.dataset.device);
                });
            }
        }
        const balSlider = card.querySelector('.balance-slider');
        if (balSlider && document.activeElement !== balSlider && d.balance !== undefined) {
            balSlider.value = Math.round((d.balance || 0) * 100);
            const balLabel = balSlider.parentElement.querySelector('.balance-value');
            if (balLabel) {
                const bv = d.balance || 0;
                const abs = Math.round(Math.abs(bv) * 100);
                balLabel.textContent = bv < 0 ? `L ${abs}%` : bv > 0 ? `R ${abs}%` : '0';
            }
        }
        if (!canApply) return;
        // 已释放锁或未锁定：应用实际值
        const slider = card.querySelector('.volume-slider');
        if (slider && document.activeElement !== slider) {
            slider.max = 100;
            slider.value = Math.min(d.volume || 0, 100);
        }
        const volText = card.querySelector('.volume-text');
        if (volText && !volText.classList.contains('muted-text')) {
            volText.textContent = `${Math.min(d.volume || 0, 100)}%`;
        }
        const muteBtn = card.querySelector('.mute-btn');
        if (muteBtn) {
            muteBtn.classList.toggle('muted', d.muted);
        }
        const chEl = card.querySelector('.channel-volumes');
        if (chEl && d.channels && d.channels.length) {
            chEl.textContent = d.channels.map(c => `${c.channel}: ${c.effective_volume ?? c.volume}%`).join(' / ');
        }
    });
}

async function loadInitialDevices() {
    const pairedDevices = await getPairedDevices();
    if (pairedDevices.length > 0) {
        _mergePairedIntoScanned(pairedDevices);
        await renderBluetoothDevices(scannedDevices);
    }
}

function _mergePairedIntoScanned(pairedDevices) {
    const pairedMap = new Map(pairedDevices.map(d => [d.mac, d]));

    // 清除陈旧配对项：此前来自配对列表(_fromPaired)但本次已不在配对列表中的设备，
    // 说明已被取消配对/移除，必须剔除，否则界面残留失效卡片。
    // 仅剔除 _fromPaired 标记项，保护本次扫描新发现的临时设备(它们无该标记)。
    scannedDevices = scannedDevices.filter(d => !(d._fromPaired && !pairedMap.has(d.mac)));

    for (const [mac, info] of pairedMap) {
        const idx = scannedDevices.findIndex(d => d.mac === mac);
        if (idx >= 0) {
            const scanRssi = scannedDevices[idx].rssi;
            const merged = { ...scannedDevices[idx], ...info, connected: info.connected ?? scannedDevices[idx].connected, _fromPaired: true };
            if (scanRssi != null && (info.rssi == null || info.rssi === '')) {
                merged.rssi = scanRssi;
            }
            scannedDevices[idx] = merged;
        } else {
            scannedDevices.push({ ...info, _fromPaired: true });
        }
    }

    if (scannedDevices.length > 100) {
        const pairedMacs = new Set(pairedMap.keys());
        scannedDevices = scannedDevices.filter(d => pairedMacs.has(d.mac) || d.paired === false);
    }
}
