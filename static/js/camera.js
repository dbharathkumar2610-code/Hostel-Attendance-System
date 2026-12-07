(function () {
  const role = document.body.dataset.role;
  if (role !== 'admin') return;

  const video = document.getElementById('cameraVideo');
  const regVideo = document.getElementById('regCameraVideo');
  const overlay = document.getElementById('overlayCanvas');
  const authPrompt = document.getElementById('cameraAuthPrompt');
  const regAuthPrompt = document.getElementById('regCameraAuthPrompt');
  const authorizeBtn = document.getElementById('authorizeCameraBtn');
  const regAuthorizeBtn = document.getElementById('regAuthorizeCameraBtn');
  const startBtn = document.getElementById('adminStartCamBtn');
  const stopBtn = document.getElementById('adminStopCamBtn');
  const mirrorBtn = document.getElementById('toggleMirrorBtn');
  const soundBtn = document.getElementById('toggleSoundBtn');
  const deviceSelect = document.getElementById('cameraDeviceSelect');
  const hwBanner = document.getElementById('cameraHardwareBanner');
  const confirmBanner = document.getElementById('liveConfirmationBanner');
  const presentOverlay = document.getElementById('livePresentOverlay');

  const globalBadge = document.getElementById('globalCameraIndicator');
  const globalBadgeText = document.getElementById('globalCameraIndicatorText');
  const feedBadge = document.getElementById('camFeedBadge');
  const feedBadgeText = document.getElementById('camFeedBadgeText');
  const regCamBadge = document.getElementById('regCamBadge');
  const regCamBadgeText = document.getElementById('regCamBadgeText');

  const camConnStatus = document.getElementById('camConnStatus');
  const faceDetectStatus = document.getElementById('faceDetectStatus');
  const recStudentName = document.getElementById('recStudentName');
  const recStudentId = document.getElementById('recStudentId');
  const recAttendanceStatus = document.getElementById('recAttendanceStatus');
  const recLastTime = document.getElementById('recLastTime');
  const unknownFaceStatus = document.getElementById('unknownFaceStatus');

  const offscreen = document.createElement('canvas');

  let stream = null;
  let mirrored = true;
  let soundEnabled = true;
  let audioCtx = null;
  let monitorTimer = null;
  let reconnectTimer = null;
  let isAnalyzing = false;
  let isAuthorized = false;
  let maintenanceStopped = false;
  let lastNotifiedKey = '';
  let lastRecognizedLiveId = null;
  let lastBeepStudentId = null;
  let lastBeepAt = 0;

  function unlockAudio() {
    if (!soundEnabled) return;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!audioCtx) audioCtx = new Ctx();
      if (audioCtx.state === 'suspended') {
        audioCtx.resume().catch(() => {});
      }
    } catch {
      // ignore audio init error
    }
  }

  function playPresentBeep() {
    if (!soundEnabled) return;
    try {
      unlockAudio();
      if (!audioCtx) return;
      const now = audioCtx.currentTime;

      const osc1 = audioCtx.createOscillator();
      const gain1 = audioCtx.createGain();
      osc1.type = 'sine';
      osc1.frequency.setValueAtTime(880, now);
      gain1.gain.setValueAtTime(0.001, now);
      gain1.gain.exponentialRampToValueAtTime(0.22, now + 0.015);
      gain1.gain.exponentialRampToValueAtTime(0.001, now + 0.12);
      osc1.connect(gain1);
      gain1.connect(audioCtx.destination);
      osc1.start(now);
      osc1.stop(now + 0.13);

      const osc2 = audioCtx.createOscillator();
      const gain2 = audioCtx.createGain();
      osc2.type = 'sine';
      osc2.frequency.setValueAtTime(1174.66, now + 0.13);
      gain2.gain.setValueAtTime(0.001, now + 0.13);
      gain2.gain.exponentialRampToValueAtTime(0.25, now + 0.145);
      gain2.gain.exponentialRampToValueAtTime(0.001, now + 0.30);
      osc2.connect(gain2);
      gain2.connect(audioCtx.destination);
      osc2.start(now + 0.13);
      osc2.stop(now + 0.31);
    } catch {
      // ignore if audio blocked prior to gesture
    }
  }

  document.addEventListener('pointerdown', unlockAudio);

  function setIndicator(state, label) {
    const cls = state === 'active' ? 'pill ok' : state === 'error' ? 'pill err' : 'pill warn';
    globalBadge.className = cls;
    globalBadgeText.textContent = label;
    feedBadge.className = cls;
    feedBadgeText.textContent = label;
    if (regCamBadge && regCamBadgeText) {
      regCamBadge.className = cls;
      regCamBadgeText.textContent = label;
    }
  }

  function showHwBanner(text, type = 'err') {
    hwBanner.textContent = text;
    hwBanner.className = `banner ${type}`;
    hwBanner.classList.remove('hidden');
  }

  function hideHwBanner() {
    hwBanner.classList.add('hidden');
  }

  function showLiveConfirmation(text, type = 'ok') {
    confirmBanner.textContent = text;
    confirmBanner.className = `banner ${type}`;
    confirmBanner.classList.remove('hidden');
  }

  function hidePresentState() {
    if (presentOverlay) {
      presentOverlay.classList.add('hidden');
      presentOverlay.classList.remove('unknown');
    }
  }

  function showPresentState() {
    if (presentOverlay) {
      presentOverlay.textContent = 'PRESENT';
      presentOverlay.classList.remove('unknown', 'hidden');
    }
  }

  function showUnknownState() {
    if (presentOverlay) {
      presentOverlay.textContent = 'UNKNOWN FACE';
      presentOverlay.classList.add('unknown');
      presentOverlay.classList.remove('hidden');
    }
  }

  function attachStreamToVideos(mediaStream) {
    video.srcObject = mediaStream;
    if (regVideo) {
      regVideo.srcObject = mediaStream;
    }
  }

  function getActiveVideoElement() {
    if (regVideo && !regVideo.closest('.tab-panel')?.classList.contains('hidden') && regVideo.readyState >= 2 && regVideo.videoWidth) {
      return regVideo;
    }
    if (video && video.readyState >= 2 && video.videoWidth) {
      return video;
    }
    if (regVideo && regVideo.readyState >= 2 && regVideo.videoWidth) {
      return regVideo;
    }
    return null;
  }

  async function logCameraHardware(status, details) {
    const label = deviceSelect.options[deviceSelect.selectedIndex]?.textContent || 'Primary Attendance Camera';
    try {
      await fetch('/api/camera/hardware-event', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status, device_name: label, details })
      });
    } catch {
      // ignore transient network errors during disconnect
    }
  }

  async function loadCameraDevices() {
    if (!navigator.mediaDevices?.enumerateDevices) return;
    try {
      const devices = await navigator.mediaDevices.enumerateDevices();
      const cams = devices.filter((d) => d.kind === 'videoinput');
      const current = deviceSelect.value;
      deviceSelect.innerHTML = '';
      if (cams.length === 0) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = 'No Camera Detected';
        deviceSelect.appendChild(opt);
      } else {
        cams.forEach((cam, idx) => {
          const opt = document.createElement('option');
          opt.value = cam.deviceId;
          opt.textContent = cam.label || `Camera ${idx + 1}`;
          deviceSelect.appendChild(opt);
        });
      }
      if (current) deviceSelect.value = current;
    } catch {
      // ignore enumerateDevices failure
    }
  }

  function clearOverlay() {
    const ctx = overlay.getContext('2d');
    if (ctx) ctx.clearRect(0, 0, overlay.width, overlay.height);
  }

  function drawFaceBoxes(results, frameW, frameH) {
    if (!frameW || !frameH) return;
    overlay.width = video.clientWidth || frameW;
    overlay.height = video.clientHeight || frameH;
    const ctx = overlay.getContext('2d');
    ctx.clearRect(0, 0, overlay.width, overlay.height);

    const scaleX = overlay.width / frameW;
    const scaleY = overlay.height / frameH;

    for (const item of results) {
      if (!item.box) continue;
      let { x, y, w, h } = item.box;
      if (mirrored) {
        x = frameW - (x + w);
      }
      const rx = x * scaleX;
      const ry = y * scaleY;
      const rw = w * scaleX;
      const rh = h * scaleY;

      ctx.strokeStyle = item.recognized ? '#22c55e' : '#ef4444';
      ctx.lineWidth = 3;
      ctx.strokeRect(rx, ry, rw, rh);

      const label = item.recognized
        ? `PRESENT • ${item.student_name} (${item.student_id})`
        : 'Unknown Face';
      ctx.font = '600 13px system-ui, sans-serif';
      const tw = ctx.measureText(label).width + 14;
      ctx.fillStyle = item.recognized ? 'rgba(22, 163, 74, 0.92)' : 'rgba(220, 38, 38, 0.88)';
      ctx.fillRect(rx, Math.max(0, ry - 24), tw, 22);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(label, rx + 7, Math.max(15, ry - 8));
    }
  }

  function stopLocalStreamOnly() {
    if (monitorTimer) {
      clearInterval(monitorTimer);
      monitorTimer = null;
    }
    if (stream) {
      stream.getTracks().forEach((t) => {
        t.onended = null;
        t.stop();
      });
      stream = null;
    }
    attachStreamToVideos(null);
    clearOverlay();
    hidePresentState();
  }

  function scheduleReconnect() {
    if (reconnectTimer || maintenanceStopped || !isAuthorized) return;
    reconnectTimer = setInterval(async () => {
      if (maintenanceStopped || !isAuthorized || stream) {
        clearInterval(reconnectTimer);
        reconnectTimer = null;
        return;
      }
      camConnStatus.textContent = 'Reconnecting...';
      await startCameraStream({ isReconnect: true });
    }, 3000);
  }

  function handleCameraDisconnect(reason) {
    stopLocalStreamOnly();
    setIndicator('error', 'HARDWARE ERROR — RECONNECTING');
    camConnStatus.textContent = 'Hardware Error (Disconnected)';
    faceDetectStatus.textContent = 'Paused (Camera Disconnected)';
    startBtn.disabled = false;
    stopBtn.disabled = true;
    showHwBanner(`Hardware Error: ${reason}. Attempting automatic reconnection every 3s...`, 'err');
    logCameraHardware('Error', reason);
    scheduleReconnect();
  }

  async function analyzeCurrentFrame() {
    if (isAnalyzing || !stream || maintenanceStopped) return;
    // Keep camera always-on in registration tab, while pausing auto-attendance during registration capture
    const regTab = document.getElementById('tab-faces');
    if (regTab && !regTab.classList.contains('hidden')) return;

    const activeVideo = getActiveVideoElement();
    if (!activeVideo) return;

    const track = stream.getVideoTracks()[0];
    if (!track || track.readyState !== 'live') {
      handleCameraDisconnect('Video track is no longer live');
      return;
    }

    isAnalyzing = true;
    try {
      const w = activeVideo.videoWidth;
      const h = activeVideo.videoHeight;
      offscreen.width = w;
      offscreen.height = h;
      const ctx = offscreen.getContext('2d');
      ctx.drawImage(activeVideo, 0, 0, w, h);

      const blob = await new Promise((resolve) => offscreen.toBlob(resolve, 'image/jpeg', 0.85));
      if (!blob) return;

      const form = new FormData();
      form.append('frame', blob, 'frame.jpg');

      const res = await fetch('/api/camera/analyze', { method: 'POST', body: form });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        if (data.maintenance_stopped) {
          stopCameraForMaintenance(false);
        }
        return;
      }

      if (!data.face_detected) {
        clearOverlay();
        hidePresentState();
        confirmBanner.classList.add('hidden');
        lastNotifiedKey = '';
        lastRecognizedLiveId = null;
        lastBeepStudentId = null;
        recStudentName.textContent = '—';
        recStudentId.textContent = '—';
        recLastTime.textContent = '—';
        faceDetectStatus.textContent = 'Scanning (2s cycle) — No Face in View';
        unknownFaceStatus.textContent = 'No unknown faces detected';
        unknownFaceStatus.style.color = '';
        recAttendanceStatus.textContent = 'Waiting for registered face';
        recAttendanceStatus.style.color = '';
        return;
      }

      drawFaceBoxes(data.results || [], data.frame_width, data.frame_height);
      faceDetectStatus.textContent = `Face Detected (${data.face_count})`;

      if (data.primary) {
        const p = data.primary;
        showPresentState();
        recStudentName.textContent = p.student_name;
        recStudentId.textContent = p.student_id;
        recAttendanceStatus.textContent = `PRESENT — ${p.attendance_status} (${Math.round(p.confidence * 100)}%)`;
        recAttendanceStatus.style.color = '#86efac';
        recLastTime.textContent = `${p.attendance_date} ${p.attendance_time}`;

        const nowMs = Date.now();
        const shouldBeep =
          p.attendance_marked ||
          lastBeepStudentId !== p.student_id ||
          nowMs - lastBeepAt >= 5000;

        if (shouldBeep) {
          playPresentBeep();
          lastBeepStudentId = p.student_id;
          lastBeepAt = nowMs;
        }

        const notifyKey = `${p.student_id}:${p.attendance_date}:${p.attendance_marked}`;
        if (p.attendance_marked) {
          showLiveConfirmation(
            `PRESENT: ${p.student_name} (${p.student_id}) marked Present at ${p.attendance_time}`,
            'ok'
          );
        } else if (lastNotifiedKey !== notifyKey) {
          showLiveConfirmation(
            `PRESENT: ${p.student_name} (${p.student_id}) — Marked today at ${p.attendance_time}`,
            'ok'
          );
        }
        if (window.HostelDashboard && (p.attendance_marked || p.live_popup_triggered || lastRecognizedLiveId !== p.student_id)) {
          window.HostelDashboard.onLiveRecognition(p);
        }
        lastRecognizedLiveId = p.student_id;
        lastNotifiedKey = notifyKey;
      } else {
        showUnknownState();
        showLiveConfirmation('UNKNOWN FACE DETECTED — Attendance NOT Marked', 'err');
        lastNotifiedKey = '';
        lastRecognizedLiveId = null;
        lastBeepStudentId = null;
        recStudentName.textContent = 'Unknown Face';
        recStudentId.textContent = '—';
        recLastTime.textContent = '—';
        recAttendanceStatus.textContent = 'Unknown — Attendance Not Marked';
        recAttendanceStatus.style.color = '#fca5a5';
      }

      if (data.unknown_detected) {
        unknownFaceStatus.textContent = 'Warning: Unknown Face Detected — Attendance NOT Marked';
        unknownFaceStatus.style.color = '#fca5a5';
      } else {
        unknownFaceStatus.textContent = 'No unknown faces detected';
        unknownFaceStatus.style.color = '#86efac';
      }
    } catch {
      // Transient fetch hiccup; next interval retries cleanly
    } finally {
      isAnalyzing = false;
    }
  }

  async function startCameraStream({ isReconnect = false } = {}) {
    if (!navigator.mediaDevices?.getUserMedia) {
      setIndicator('error', 'CAMERA API UNAVAILABLE');
      camConnStatus.textContent = 'Unavailable (Use localhost or HTTPS)';
      showHwBanner('Browser camera API requires http://localhost or https://.', 'err');
      return false;
    }

    stopLocalStreamOnly();
    try {
      const deviceId = deviceSelect.value;
      const constraints = {
        video: deviceId ? { deviceId: { exact: deviceId } } : { facingMode: 'user', width: { ideal: 640 }, height: { ideal: 480 } },
        audio: false
      };
      stream = await navigator.mediaDevices.getUserMedia(constraints);
      attachStreamToVideos(stream);
      await video.play().catch(() => {});
      if (regVideo) await regVideo.play().catch(() => {});
      await loadCameraDevices();

      const track = stream.getVideoTracks()[0];
      if (track) {
        track.addEventListener('ended', () => {
          if (!maintenanceStopped) {
            handleCameraDisconnect('Camera device disconnected unexpectedly');
          }
        });
      }

      if (reconnectTimer) {
        clearInterval(reconnectTimer);
        reconnectTimer = null;
      }

      authPrompt.classList.add('hidden');
      if (regAuthPrompt) regAuthPrompt.classList.add('hidden');
      hideHwBanner();
      setIndicator('active', 'CAMERA ACTIVE — AUTO MONITORING');
      camConnStatus.textContent = 'Connected (Always-On)';
      faceDetectStatus.textContent = 'Scanning face (2s cycle)...';
      startBtn.disabled = true;
      stopBtn.disabled = false;

      if (isReconnect) {
        await logCameraHardware('Connected', 'Camera automatically reconnected and resumed monitoring.');
      }

      monitorTimer = setInterval(analyzeCurrentFrame, 2000);
      setTimeout(analyzeCurrentFrame, 2000);
      return true;
    } catch (err) {
      setIndicator('error', 'CAMERA HARDWARE ERROR');
      camConnStatus.textContent = `Error: ${err.name || err.message}`;
      faceDetectStatus.textContent = 'Inactive';
      startBtn.disabled = false;
      stopBtn.disabled = true;
      showHwBanner(`Camera Hardware/Permission Error: ${err.message}. Retrying connection...`, 'err');
      await logCameraHardware('Error', `Camera open failed: ${err.message}`);
      scheduleReconnect();
      return false;
    }
  }

  async function authorizeAndStart() {
    unlockAudio();
    const ok = await startCameraStream();
    if (!ok) return;
    isAuthorized = true;
    maintenanceStopped = false;
    const label = deviceSelect.options[deviceSelect.selectedIndex]?.textContent || 'Primary Attendance Camera';
    await fetch('/api/camera/authorize', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ authorized: true, device_name: label })
    });
    if (window.HostelDashboard) window.HostelDashboard.loadAll();
  }

  async function stopCameraForMaintenance(notifyServer = true) {
    maintenanceStopped = true;
    if (reconnectTimer) {
      clearInterval(reconnectTimer);
      reconnectTimer = null;
    }
    stopLocalStreamOnly();
    setIndicator('warn', 'MAINTENANCE STOPPED');
    camConnStatus.textContent = 'Stopped (Admin Maintenance)';
    faceDetectStatus.textContent = 'Paused for maintenance';
    startBtn.disabled = false;
    stopBtn.disabled = true;
    showHwBanner('Camera monitoring is paused by administrator for maintenance.', 'warn');

    if (notifyServer) {
      const label = deviceSelect.options[deviceSelect.selectedIndex]?.textContent || 'Primary Attendance Camera';
      await fetch('/api/camera/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'stop', device_name: label })
      });
      if (window.HostelDashboard) window.HostelDashboard.loadAll();
    }
  }

  async function startCameraFromAdminControl() {
    unlockAudio();
    maintenanceStopped = false;
    isAuthorized = true;
    const label = deviceSelect.options[deviceSelect.selectedIndex]?.textContent || 'Primary Attendance Camera';
    await fetch('/api/camera/control', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'start', device_name: label })
    });
    await startCameraStream();
    if (window.HostelDashboard) window.HostelDashboard.loadAll();
  }

  authorizeBtn.addEventListener('click', authorizeAndStart);
  if (regAuthorizeBtn) regAuthorizeBtn.addEventListener('click', authorizeAndStart);
  startBtn.addEventListener('click', startCameraFromAdminControl);
  stopBtn.addEventListener('click', () => stopCameraForMaintenance(true));

  mirrorBtn.addEventListener('click', () => {
    mirrored = !mirrored;
    video.classList.toggle('mirrored', mirrored);
    if (regVideo) regVideo.classList.toggle('mirrored', mirrored);
    mirrorBtn.textContent = `Mirror: ${mirrored ? 'On' : 'Off'}`;
  });

  if (soundBtn) {
    soundBtn.addEventListener('click', () => {
      soundEnabled = !soundEnabled;
      soundBtn.textContent = `Beep Sound: ${soundEnabled ? 'On' : 'Muted'}`;
      if (soundEnabled) {
        playPresentBeep();
      }
    });
  }

  deviceSelect.addEventListener('change', () => {
    if (stream && !maintenanceStopped) {
      startCameraStream();
    }
  });

  // Ensure both tab videos keep playing smoothly whenever tabs switch
  document.querySelectorAll('.tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (stream) {
        video.play().catch(() => {});
        if (regVideo) regVideo.play().catch(() => {});
      }
    });
  });

  if (navigator.mediaDevices?.addEventListener) {
    navigator.mediaDevices.addEventListener('devicechange', async () => {
      await loadCameraDevices();
      if (isAuthorized && !maintenanceStopped && !stream) {
        startCameraStream({ isReconnect: true });
      }
    });
  }

  async function initCameraState() {
    await loadCameraDevices();
    try {
      const res = await fetch('/api/camera/status');
      const data = await res.json();
      if (!data.ok) return;

      isAuthorized = Boolean(data.camera_authorized);
      maintenanceStopped = Boolean(data.camera_maintenance_stopped);

      if (isAuthorized && !maintenanceStopped) {
        // Automatic resume on application restart / page reload
        authPrompt.classList.add('hidden');
        if (regAuthPrompt) regAuthPrompt.classList.add('hidden');
        await startCameraStream();
      } else if (maintenanceStopped) {
        authPrompt.classList.add('hidden');
        if (regAuthPrompt) regAuthPrompt.classList.add('hidden');
        setIndicator('warn', 'MAINTENANCE STOPPED');
        camConnStatus.textContent = 'Stopped (Maintenance)';
        faceDetectStatus.textContent = 'Paused for maintenance';
        startBtn.disabled = false;
        stopBtn.disabled = true;
        showHwBanner('Camera monitoring was paused for maintenance. Click Start Camera to resume.', 'warn');
      } else {
        setIndicator('warn', 'AWAITING OPERATOR AUTHORIZATION');
        camConnStatus.textContent = 'Awaiting Operator Permission';
        authPrompt.classList.remove('hidden');
        if (regAuthPrompt) regAuthPrompt.classList.remove('hidden');
      }
    } catch {
      setIndicator('error', 'SERVER UNREACHABLE');
    }
  }

  window.HostelCamera = {
    clearRecognitionState() {
      clearOverlay();
      hidePresentState();
      confirmBanner.classList.add('hidden');
      lastNotifiedKey = '';
      lastRecognizedLiveId = null;
      lastBeepStudentId = null;
      recStudentName.textContent = '—';
      recStudentId.textContent = '—';
      recLastTime.textContent = '—';
      recAttendanceStatus.textContent = 'Waiting';
      recAttendanceStatus.style.color = '';
      unknownFaceStatus.textContent = 'No unknown faces detected';
      unknownFaceStatus.style.color = '';
    },
    async captureFrameBlob() {
      const activeVideo = getActiveVideoElement();
      if (!stream || !activeVideo) return null;
      offscreen.width = activeVideo.videoWidth;
      offscreen.height = activeVideo.videoHeight;
      const ctx = offscreen.getContext('2d');
      ctx.drawImage(activeVideo, 0, 0, offscreen.width, offscreen.height);
      return new Promise((resolve) => offscreen.toBlob(resolve, 'image/jpeg', 0.92));
    }
  };

  initCameraState();
})();
