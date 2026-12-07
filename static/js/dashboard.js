(function () {
  const role = document.body.dataset.role;
  const username = document.body.dataset.username || role;
  let capturedFaceBlob = null;
  let preferredFaceStudentId = '';
  let cachedStudents = [];
  let cachedAttendance = [];
  let cachedNotifications = [];
  let cachedSelfStudent = null;
  let cachedSelfEmail = '';
  let lastPolledNotifId = 0;
  let lastLivePresentSeq = 0;
  let cachedLivePresent = null;
  let notifPollStarted = false;
  const rtChannel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('hostel_attendance_rt') : null;

  function broadcastRealtime(reason = 'sync') {
    try {
      rtChannel?.postMessage({ reason, at: Date.now() });
    } catch {}
  }
  let notifAudioCtx = null;
  let ffAutoTimer = null;

  // Per-section tracking so clicking Refresh clears existing displayed rows (while DB stays intact)
  // and only newly added items appear until "Show All" or page reload.
  const clearedSets = {
    liveFeed: new Set(),
    students: new Set(),
    mentors: new Set(),
    faces: new Set(),
    attendance: new Set(),
    notifications: new Set(),
    hardware: new Set(),
    backups: new Set(),
    activity: new Set(),
    timeline: new Set()
  };
  const lastRecords = {
    liveFeed: [],
    students: [],
    mentors: [],
    faces: [],
    attendance: [],
    notifications: [],
    hardware: [],
    backups: [],
    activity: [],
    timeline: []
  };

  function markSectionCleared(key, idField = 'id') {
    (lastRecords[key] || []).forEach((item) => {
      if (item && item[idField] !== undefined) {
        clearedSets[key].add(item[idField]);
      }
    });
  }

  function filterCleared(key, items, idField = 'id') {
    lastRecords[key] = items || [];
    const hiddenSet = clearedSets[key];
    return (items || []).filter((item) => !hiddenSet.has(item[idField]));
  }

  // Tab Navigation
  const tabBtns = document.querySelectorAll('.tab-btn');
  const tabPanels = document.querySelectorAll('.tab-panel');

  function activateTab(tabId) {
    tabBtns.forEach((b) => b.classList.toggle('active', b.dataset.tab === tabId));
    tabPanels.forEach((p) => p.classList.toggle('hidden', p.id !== tabId));
  }

  tabBtns.forEach((btn) => {
    btn.addEventListener('click', () => activateTab(btn.dataset.tab));
  });

  // Sign Out (clears only this tab's token & session cookie if matching)
  function getTabToken() {
    try {
      return sessionStorage.getItem('hostelTabToken') || '';
    } catch {
      return '';
    }
  }

  document.getElementById('logoutBtn')?.addEventListener('click', async () => {
    try {
      await fetch('/api/auth/logout', { method: 'POST' });
    } catch {}
    try {
      sessionStorage.removeItem('hostelTabToken');
    } catch {}
    window.location.href = '/login';
  });

  document.getElementById('adminOpenStudentTabBtn')?.addEventListener('click', async () => {
    const res = await fetch('/api/admin/open-student-tab', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({})
    });
    const data = await res.json();
    if (data && data.ok && data.url) {
      window.open(data.url, '_blank');
    } else {
      alert((data && data.error) || 'No active student available to open.');
    }
  });

  function setStatus(id, text, type = '') {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    el.className = `status-msg ${type}`.trim();
  }

  function escapeHtml(val) {
    return String(val ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function getLocalDateString() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  }

  function renderNotifCell(latest) {
    if (!latest) {
      return `<span style="color: var(--muted);">No notifications</span>`;
    }
    const statusCls = latest.delivery_status === 'Acknowledged' ? 'ok' : 'warn';
    const shortMsg =
      latest.message && latest.message.length > 52
        ? `${latest.message.slice(0, 52)}...`
        : latest.message || '';
    const ts = (latest.timestamp || '').replace('T', ' ').slice(0, 16);
    return `
      <div style="min-width: 190px; white-space: normal;">
        <span class="pill ${statusCls}" style="font-size: 0.72rem; padding: 2px 8px;">${escapeHtml(latest.delivery_status)}</span>
        <div style="font-size: 0.82rem; margin-top: 4px;">${escapeHtml(shortMsg)}</div>
        <small style="color: var(--muted);">${escapeHtml(ts)}</small>
      </div>
    `;
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: 'no-store' });
    if (res.status === 401) {
      try {
        sessionStorage.removeItem('hostelTabToken');
      } catch {}
      window.location.href = '/login';
      return null;
    }
    return res.json();
  }

  function clearTableBody(tbodyId, colSpan = 8, message = 'Cleared — ready for new entries (click Show All to view earlier records).') {
    const el = document.getElementById(tbodyId);
    if (el) {
      el.innerHTML = `<tr><td colspan="${colSpan}" style="color: var(--muted);">${escapeHtml(message)}</td></tr>`;
    }
  }

  function clearInputs(...ids) {
    ids.forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.value = '';
    });
  }

  function clearForms(...ids) {
    ids.forEach((id) => {
      const form = document.getElementById(id);
      if (form && typeof form.reset === 'function') form.reset();
    });
  }

  function bindRefreshButton(btnId, key, loaderFn) {
    const btn = document.getElementById(btnId);
    if (!btn) return;
    btn.addEventListener('click', async () => {
      const originalText = btn.textContent;
      btn.disabled = true;
      btn.textContent = 'Refreshing...';
      try {
        if (key && clearedSets[key]) clearedSets[key].clear();
        await Promise.all([loaderFn(), loadSummary()]);
        btn.textContent = 'Refreshed';
      } catch {
        btn.textContent = 'Retry';
      } finally {
        setTimeout(() => {
          btn.disabled = false;
          btn.textContent = originalText;
        }, 800);
      }
    });
  }

  function bindClearButton(btnId, clearFn) {
    const btn = document.getElementById(btnId);
    if (!btn) return;
    btn.addEventListener('click', () => {
      const originalText = btn.textContent;
      if (clearFn) clearFn();
      btn.textContent = 'Cleared';
      setTimeout(() => {
        btn.textContent = originalText;
      }, 800);
    });
  }

  function drawPieChart(canvasId, legendId, slices, centerLabel = 'Total') {
    const canvas = document.getElementById(canvasId);
    const legendEl = document.getElementById(legendId);
    if (!canvas || !legendEl) return;

    const ctx = canvas.getContext('2d');
    const w = canvas.width;
    const h = canvas.height;
    const cx = w / 2;
    const cy = h / 2;
    const radius = Math.min(w, h) / 2 - 8;
    ctx.clearRect(0, 0, w, h);

    const total = slices.reduce((sum, s) => sum + Math.max(0, Number(s.value) || 0), 0);
    if (total === 0) {
      ctx.beginPath();
      ctx.arc(cx, cy, radius, 0, Math.PI * 2);
      ctx.fillStyle = '#1e293b';
      ctx.fill();
      ctx.beginPath();
      ctx.arc(cx, cy, radius * 0.56, 0, Math.PI * 2);
      ctx.fillStyle = '#162033';
      ctx.fill();
      ctx.fillStyle = '#94a3b8';
      ctx.font = '600 13px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('No Data', cx, cy);
    } else {
      let startAngle = -Math.PI / 2;
      for (const s of slices) {
        const val = Math.max(0, Number(s.value) || 0);
        if (val <= 0) continue;
        const sliceAngle = (val / total) * Math.PI * 2;
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.arc(cx, cy, radius, startAngle, startAngle + sliceAngle);
        ctx.closePath();
        ctx.fillStyle = s.color;
        ctx.fill();
        startAngle += sliceAngle;
      }
      // Donut cutout for crisp readability
      ctx.beginPath();
      ctx.arc(cx, cy, radius * 0.56, 0, Math.PI * 2);
      ctx.fillStyle = '#162033';
      ctx.fill();

      ctx.fillStyle = '#f1f5f9';
      ctx.font = '700 20px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(String(total), cx, cy - 8);
      ctx.fillStyle = '#94a3b8';
      ctx.font = '600 11px system-ui, sans-serif';
      ctx.fillText(centerLabel, cx, cy + 12);
    }

    legendEl.innerHTML = slices
      .map((s) => {
        const val = Math.max(0, Number(s.value) || 0);
        const pct = total > 0 ? Math.round((val / total) * 100) : 0;
        return `
        <div class="pie-legend-item">
          <div class="pie-legend-left">
            <span class="pie-swatch" style="background: ${escapeHtml(s.color)};"></span>
            <span>${escapeHtml(s.label)}</span>
          </div>
          <strong>${val} (${pct}%)</strong>
        </div>`;
      })
      .join('');
  }

  function syncStudentEditForm(force = false) {
    const form = document.getElementById('studentProfileEditForm');
    if (!form || !cachedSelfStudent) return;
    if (!force && form.contains(document.activeElement)) return;
    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.value = v || '';
    };
    setVal('spEditName', cachedSelfStudent.name);
    setVal('spEditRoom', cachedSelfStudent.room_number);
    setVal('spEditPhone', cachedSelfStudent.phone);
    setVal('spEditEmail', cachedSelfEmail);
  }

  async function loadSummary() {
    const data = await apiGet('/api/dashboard/summary');
    if (!data || !data.ok) return;

    if (role === 'admin') {
      document.getElementById('kpiTotalStudents').textContent = data.total_students;
      document.getElementById('kpiPresentToday').textContent = data.present_today;
      document.getElementById('kpiAbsentToday').textContent = data.absent_today;
      document.getElementById('kpiRegisteredFaces').textContent = data.registered_faces;
      document.getElementById('kpiNotifications').textContent = data.notifications_count;

      const sb = data.student_breakdown || {};
      drawPieChart(
        'adminStudentsPieCanvas',
        'adminStudentsPieLegend',
        [
          { label: 'Present Today', value: sb.present_today ?? data.present_today, color: '#22c55e' },
          { label: 'Absent / Not Marked', value: sb.absent_today ?? data.absent_today, color: '#f59e0b' }
        ],
        'Students'
      );
      drawPieChart(
        'adminFacesPieCanvas',
        'adminFacesPieLegend',
        [
          { label: 'Face Registered', value: sb.face_registered ?? data.registered_faces, color: '#38bdf8' },
          { label: 'Pending Face', value: sb.face_pending ?? 0, color: '#64748b' }
        ],
        'Faces'
      );
    } else if (role === 'mentor') {
      document.getElementById('kpiTotalStudents').textContent = data.total_students;
      document.getElementById('kpiPresentToday').textContent = data.present_today;
      document.getElementById('kpiAbsentToday').textContent = data.absent_today;
      document.getElementById('kpiMentorRate').textContent = `${data.attendance_rate ?? 0}%`;
      document.getElementById('kpiNotifications').textContent = data.notifications_count;

      const m = data.mentor || {};
      const sched = data.schedule || {};
      document.getElementById('mpCode').textContent = m.mentor_code || '—';
      document.getElementById('mpDept').textContent = m.department || '—';
      document.getElementById('mpRemTime').textContent = sched.reminder_time || '21:00';
      document.getElementById('mpCutoffTime').textContent = sched.cutoff_time || '22:00';
      document.getElementById('mpInterval').textContent = `${sched.interval_minutes || 15} mins`;
      document.getElementById('mpUnread').textContent = data.unread_notifications ?? 0;
    } else if (role === 'student') {
      const stu = data.student || {};
      const mnt = data.mentor || {};
      const sched = data.schedule || {};
      const last = data.last_attendance || null;
      const bd = data.attendance_breakdown || {};
      cachedSelfStudent = stu;
      cachedSelfEmail = data.user_email || '';
      syncStudentEditForm();

      document.getElementById('kpiStudentCode').textContent = stu.student_id || '—';
      document.getElementById('kpiPresentToday').textContent =
        data.present_today > 0 ? `Present (${data.today_time || 'Today'})` : 'Not Marked Yet';
      document.getElementById('kpiTotalDaysPresent').textContent = data.total_days_present ?? 0;
      document.getElementById('kpiStudentRate').textContent = `${data.attendance_rate ?? 0}%`;
      document.getElementById('kpiNotifications').textContent = data.notifications_count ?? 0;

      document.getElementById('spId').textContent = stu.student_id || '—';
      document.getElementById('spName').textContent = stu.name || '—';
      document.getElementById('spDept').textContent = stu.department || '—';
      document.getElementById('spRoom').textContent = stu.room_number || '—';
      document.getElementById('spPhone').textContent = stu.phone || '—';
      if (document.getElementById('spUsername')) {
        document.getElementById('spUsername').textContent = data.username || stu.username || '—';
      }
      if (document.getElementById('spEmail')) {
        document.getElementById('spEmail').textContent = data.user_email || '—';
      }
      document.getElementById('spFace').textContent = stu.face_registered
        ? `Registered (${stu.face_count || 1})`
        : 'Pending Admin Registration';
      document.getElementById('spMentor').textContent = mnt.name
        ? `${mnt.name} (${mnt.mentor_code})`
        : stu.mentor_name || 'Unassigned';
      document.getElementById('spMentorContact').textContent = mnt.phone
        ? `${mnt.phone}${mnt.department ? ` • ${mnt.department}` : ''}`
        : mnt.email || '—';

      document.getElementById('ssRemTime').textContent = sched.reminder_time || '21:00';
      document.getElementById('ssCutoffTime').textContent = sched.cutoff_time || '22:00';
      document.getElementById('ssLastCheckin').textContent = last
        ? `${last.attendance_date} ${last.attendance_time}`
        : 'No check-ins yet';
      document.getElementById('ssUnread').textContent = data.unread_notifications ?? 0;

      drawPieChart(
        'studentPieCanvas',
        'studentPieLegend',
        [
          { label: 'Present Days', value: bd.present_days ?? data.total_days_present ?? 0, color: '#22c55e' },
          { label: 'Late Days', value: bd.late_days ?? 0, color: '#f59e0b' },
          { label: 'Absent / Missed', value: bd.absent_days ?? 0, color: '#ef4444' }
        ],
        'Days'
      );
    }
  }

  function renderAdminStudentFolders(students) {
    const grid = document.getElementById('adminStudentFoldersGrid');
    const countPill = document.getElementById('adminFolderCountPill');
    if (countPill) {
      countPill.textContent = `${students.length} Student${students.length === 1 ? '' : 's'}`;
    }
    if (!grid) return;
    if (students.length === 0) {
      grid.innerHTML = `<div style="color: var(--muted);">No students in folder yet.</div>`;
      return;
    }
    grid.innerHTML = students
      .map(
        (s) => `
      <button type="button" class="folder-card" onclick="window.HostelDashboard.editStudent(${s.id})">
        <div class="folder-top">
          <span class="folder-title">&#128193; ${escapeHtml(s.name)}</span>
          <span class="pill ${s.today_status === 'Present' ? 'ok' : 'warn'}" style="font-size: 0.72rem; padding: 2px 8px;">${escapeHtml(s.today_status)}</span>
        </div>
        <div class="folder-meta"><strong>${escapeHtml(s.student_id)}</strong> • ${escapeHtml(s.department || '—')}${s.room_number ? ` • Rm ${escapeHtml(s.room_number)}` : ''}</div>
        <div class="folder-meta">${s.face_registered ? 'Face Registered' : 'Face Pending'} • ${s.total_present_days ?? 0} Present</div>
      </button>`
      )
      .join('');
  }

  async function switchStudentFolder(studentDbId) {
    const res = await fetch('/api/student/switch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ student_db_id: studentDbId })
    });
    const data = await res.json();
    if (data && data.ok && data.tab_token) {
      try {
        sessionStorage.setItem('hostelTabToken', data.tab_token);
      } catch {}
      window.location.href = '/dashboard?tab_token=' + encodeURIComponent(data.tab_token);
    }
  }

  let lastFolderStatusMap = null;
  let lastFolderVerifiedMap = null;

  async function loadStudentFolders() {
    if (role !== 'student') return;
    const data = await apiGet('/api/student/folders');
    if (!data || !data.ok) return;
    const folders = data.folders || [];

    // If any other student's attendance just flipped to Present or was verified on camera, pop an alert!
    if (lastFolderStatusMap && lastFolderVerifiedMap) {
      for (const f of folders) {
        const prevStatus = lastFolderStatusMap.get(f.id);
        const prevSeq = lastFolderVerifiedMap.get(f.id) || 0;
        const curSeq = f.last_verified_seq || 0;
        if (!f.is_current && ((prevStatus && prevStatus !== 'Present' && f.today_status === 'Present') || curSeq > prevSeq)) {
          playNotifChime();
          showPresentFolderToast(f);
        }
      }
    }
    lastFolderStatusMap = new Map(folders.map((f) => [f.id, f.today_status]));
    lastFolderVerifiedMap = new Map(folders.map((f) => [f.id, f.last_verified_seq || 0]));

    const grid = document.getElementById('studentFoldersGrid');
    const countPill = document.getElementById('stuFolderCountPill');
    if (countPill) {
      countPill.textContent = `${folders.length} Student${folders.length === 1 ? '' : 's'}`;
    }
    if (!grid) return;
    if (folders.length === 0) {
      grid.innerHTML = `<div style="color: var(--muted);">No registered students found yet.</div>`;
      return;
    }
    grid.innerHTML = folders
      .map(
        (f) => `
      <button type="button" class="folder-card ${f.is_current ? 'active' : ''}" data-stu-folder-id="${f.id}">
        <div class="folder-top">
          <span class="folder-title">&#128193; ${escapeHtml(f.name)}</span>
          <span class="pill ${f.today_status === 'Present' ? 'ok' : 'warn'}" style="font-size: 0.72rem; padding: 2px 8px;">${escapeHtml(f.today_status)}${f.unread_alerts > 0 ? ` • ${f.unread_alerts} Alert` : ''}</span>
        </div>
        <div class="folder-meta"><strong>${escapeHtml(f.student_id)}</strong> • ${escapeHtml(f.department || '—')}${f.room_number ? ` • Rm ${escapeHtml(f.room_number)}` : ''}</div>
        <div class="folder-meta">${f.is_current ? 'Active in This Tab' : 'Click to Open Student ID'}</div>
      </button>`
      )
      .join('');
    grid.querySelectorAll('[data-stu-folder-id]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (btn.classList.contains('active')) return;
        switchStudentFolder(Number(btn.dataset.stuFolderId));
      });
    });
  }

  function renderStudentsTable() {
    const tbody = document.getElementById('studentsTableBody');
    if (!tbody) return;

    let students = filterCleared('students', cachedStudents);
    if (role === 'mentor') {
      const search = (document.getElementById('mentorSearchInput')?.value || '').trim().toLowerCase();
      const statusFilter = document.getElementById('mentorStatusFilter')?.value || '';
      if (search) {
        students = students.filter((s) =>
          `${s.student_id} ${s.name} ${s.department} ${s.room_number || ''}`.toLowerCase().includes(search)
        );
      }
      if (statusFilter) {
        students = students.filter((s) => s.today_status === statusFilter);
      }
    }

    if (role === 'admin') {
      renderAdminStudentFolders(students);
    }

    if (students.length === 0) {
      const msg =
        cachedStudents.length > 0 && clearedSets.students.size > 0
          ? 'Cleared — click Refresh to reload from database.'
          : 'No matching students found in database.';
      tbody.innerHTML = `<tr><td colspan="${role === 'admin' ? 12 : 9}" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      return;
    }

    if (role === 'admin') {
      tbody.innerHTML = students
        .map(
          (s) => `
        <tr>
          <td><strong>${escapeHtml(s.student_id)}</strong></td>
          <td>${escapeHtml(s.name)}</td>
          <td>${escapeHtml(s.department)}</td>
          <td>${escapeHtml(s.room_number || '—')}</td>
          <td>${escapeHtml(s.phone || '—')}</td>
          <td>${escapeHtml(s.username || '—')}</td>
          <td>${escapeHtml(s.mentor_name || 'Unassigned')}</td>
          <td><span class="pill ${s.today_status === 'Present' ? 'ok' : 'warn'}">${escapeHtml(s.today_status)}${s.today_time ? ` (${escapeHtml(s.today_time)})` : ''}</span></td>
          <td>${s.total_present_days ?? 0} (${s.attendance_rate ?? 0}%)</td>
          <td><span class="pill ${s.face_registered ? 'ok' : 'warn'}">${s.face_registered ? `Registered (${s.face_count})` : 'Not Registered'}</span></td>
          <td>${renderNotifCell(s.latest_notification)}</td>
          <td>
            <div class="controls-row" style="gap: 6px;">
              ${s.today_status !== 'Present' ? `<button type="button" class="btn btn-sm btn-success" onclick="window.HostelDashboard.markStudentPresent('${escapeHtml(s.student_id)}')">Mark Present</button>` : ''}
              <button type="button" class="btn btn-sm btn-primary" onclick="window.HostelDashboard.editStudent(${s.id})">Edit</button>
              <button type="button" class="btn btn-sm" onclick="window.HostelDashboard.quickAlertStudent('${escapeHtml(s.student_id)}')">Alert</button>
              <button type="button" class="btn btn-sm btn-danger" onclick="window.HostelDashboard.deleteStudent(${s.id}, '${escapeHtml(s.student_id)}')">Delete</button>
            </div>
          </td>
        </tr>`
        )
        .join('');
    } else if (role === 'mentor') {
      tbody.innerHTML = students
        .map(
          (s) => `
        <tr>
          <td><strong>${escapeHtml(s.student_id)}</strong></td>
          <td>${escapeHtml(s.name)}</td>
          <td>${escapeHtml(s.department)}</td>
          <td>${escapeHtml(s.room_number || '—')}</td>
          <td><span class="pill ${s.today_status === 'Present' ? 'ok' : 'warn'}">${escapeHtml(s.today_status)}${s.today_time ? ` (${escapeHtml(s.today_time)})` : ''}</span></td>
          <td>${s.total_present_days ?? 0} (${s.attendance_rate ?? 0}%)</td>
          <td><span class="pill ${s.face_registered ? 'ok' : 'warn'}">${s.face_registered ? 'Registered' : 'Pending'}</span></td>
          <td>${renderNotifCell(s.latest_notification)}</td>
          <td>
            <button type="button" class="btn btn-sm btn-primary" onclick="window.HostelDashboard.quickMentorRemind('${escapeHtml(s.student_id)}')">Send Alert</button>
          </td>
        </tr>`
        )
        .join('');
    }
  }

  async function loadStudents() {
    if (role === 'student') return;
    const data = await apiGet('/api/students');
    if (!data || !data.ok) return;

    cachedStudents = data.students || [];
    renderStudentsTable();

    // Always keep dropdowns populated with all students so new face/notification inputs work even when table is cleared
    const opts = cachedStudents
      .map((s) => `<option value="${escapeHtml(s.student_id)}">${escapeHtml(s.student_id)} — ${escapeHtml(s.name)}</option>`)
      .join('');

    if (role === 'admin') {
      const faceSelect = document.getElementById('faceStudentSelect');
      const notifSelect = document.getElementById('notifStudentSelect');
      if (faceSelect) {
        const prevFace = preferredFaceStudentId || faceSelect.value;
        faceSelect.innerHTML = `<option value="">— Select Student —</option>` + opts;
        if (prevFace && cachedStudents.some((s) => s.student_id === prevFace)) {
          faceSelect.value = prevFace;
        }
        preferredFaceStudentId = '';
      }
      if (notifSelect) {
        const prevNotif = notifSelect.value;
        notifSelect.innerHTML = opts;
        if (prevNotif && cachedStudents.some((s) => s.student_id === prevNotif)) {
          notifSelect.value = prevNotif;
        }
      }
    } else if (role === 'mentor') {
      const mSelect = document.getElementById('mentorNotifyStudentSelect');
      if (mSelect) {
        const prev = mSelect.value;
        mSelect.innerHTML = opts || `<option value="">No assigned students</option>`;
        if (prev && cachedStudents.some((s) => s.student_id === prev)) {
          mSelect.value = prev;
        }
      }
    }
  }

  async function loadMentors() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/mentors');
    if (!data || !data.ok) return;
    const allMentors = data.mentors || [];

    const mOpts =
      `<option value="">— No Mentor —</option>` +
      allMentors.map((m) => `<option value="${m.id}">${escapeHtml(m.mentor_code)} — ${escapeHtml(m.name)}</option>`).join('');
    ['stuMentorSelect', 'editStuMentorSelect'].forEach((elId) => {
      const sel = document.getElementById(elId);
      if (sel) {
        const prev = sel.value;
        sel.innerHTML = mOpts;
        if (prev) sel.value = prev;
      }
    });

    const nmSelect = document.getElementById('notifMentorSelect');
    if (nmSelect) {
      const prevNm = nmSelect.value;
      nmSelect.innerHTML =
        allMentors.map((m) => `<option value="${m.id}">${escapeHtml(m.mentor_code)} — ${escapeHtml(m.name)}</option>`).join('') ||
        `<option value="">No mentors available</option>`;
      if (prevNm && allMentors.some((m) => String(m.id) === String(prevNm))) {
        nmSelect.value = prevNm;
      }
    }

    const tbody = document.getElementById('mentorsTableBody');
    if (tbody) {
      const mentors = filterCleared('mentors', allMentors);
      if (mentors.length === 0) {
        const msg =
          allMentors.length > 0 && clearedSets.mentors.size > 0
            ? 'Cleared — newly added mentors will appear here (click Show All to view earlier records).'
            : 'No mentors registered yet.';
        tbody.innerHTML = `<tr><td colspan="7" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
        return;
      }
      tbody.innerHTML = mentors
        .map(
          (m) => `
        <tr>
          <td><strong>${escapeHtml(m.mentor_code)}</strong></td>
          <td>${escapeHtml(m.name)}</td>
          <td>${escapeHtml(m.department)}</td>
          <td>${escapeHtml(m.phone || m.email || '—')}</td>
          <td>${m.student_count}</td>
          <td><span class="pill ok">${m.present_today_count ?? 0} Present</span> / <span class="pill warn">${m.absent_today_count ?? 0} Absent</span></td>
          <td>${renderNotifCell(m.latest_notification)}</td>
        </tr>`
        )
        .join('');
    }
  }

  async function loadFaces() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/faces');
    if (!data || !data.ok) return;
    const tbody = document.getElementById('facesTableBody');
    if (!tbody) return;
    const allFaces = data.faces || [];
    const faces = filterCleared('faces', allFaces);
    if (faces.length === 0) {
      const msg =
        allFaces.length > 0 && clearedSets.faces.size > 0
          ? 'Cleared — newly registered faces will appear here (click Show All to view earlier records).'
          : 'No faces registered yet.';
      tbody.innerHTML = `<tr><td colspan="6" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      return;
    }
    const tokParam = getTabToken() ? `&tab_token=${encodeURIComponent(getTabToken())}` : '';
    tbody.innerHTML = faces
      .map(
        (f) => `
      <tr>
        <td><img class="face-thumb" src="/api/faces/${f.id}/preview?t=${Date.now()}${tokParam}" alt="Protected face" /></td>
        <td>${escapeHtml(f.face_identifier)}</td>
        <td><strong>${escapeHtml(f.student_id)}</strong><br /><small style="color:var(--muted)">${escapeHtml(f.student_name)}</small></td>
        <td>${f.quality_score ?? '—'}</td>
        <td><span class="pill ok">Encrypted</span></td>
        <td><button type="button" class="btn btn-sm btn-danger" onclick="window.HostelDashboard.deleteFace(${f.id})">Remove</button></td>
      </tr>`
      )
      .join('');
  }

  async function loadAttendance() {
    const params = new URLSearchParams();
    const dateVal = document.getElementById('attFilterDate')?.value;
    const stuVal = document.getElementById('attFilterStudent')?.value?.trim();
    const statusVal = document.getElementById('attFilterStatus')?.value;
    if (dateVal) params.set('date', dateVal);
    if (stuVal) params.set('student_id', stuVal);
    if (statusVal) params.set('status', statusVal);

    const url = `/api/attendance${params.toString() ? '?' + params.toString() : ''}`;
    const data = await apiGet(url);
    if (!data || !data.ok) return;

    cachedAttendance = data.records || [];
    const visibleAttendance = filterCleared('attendance', cachedAttendance);
    const tbody = document.getElementById('attendanceTableBody');
    if (tbody) {
      if (visibleAttendance.length === 0) {
        const msg =
          cachedAttendance.length > 0 && clearedSets.attendance.size > 0
            ? 'Cleared — click Refresh to reload from database.'
            : 'No attendance records found in database.';
        tbody.innerHTML = `<tr><td colspan="${role === 'student' ? 9 : 10}" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      } else if (role === 'student') {
        tbody.innerHTML = visibleAttendance
          .map(
            (r) => `
          <tr>
            <td>${escapeHtml(r.attendance_date)}</td>
            <td>${escapeHtml(r.day_name || '—')}</td>
            <td>${escapeHtml(r.attendance_time)}</td>
            <td><span class="pill ${r.status === 'Present' ? 'ok' : 'warn'}">${escapeHtml(r.status)}</span></td>
            <td><span class="pill ${r.cutoff_status === 'On Time' ? 'ok' : 'warn'}">${escapeHtml(r.cutoff_status || '—')}</span></td>
            <td>${r.recognition_confidence != null ? Math.round(r.recognition_confidence * 100) + '%' : '—'}</td>
            <td>${escapeHtml(r.source)}</td>
            <td>${escapeHtml(r.mentor_name || '—')}</td>
            <td>${renderNotifCell(r.latest_notification)}</td>
          </tr>`
          )
          .join('');
      } else {
        tbody.innerHTML = visibleAttendance
          .map(
            (r) => `
          <tr>
            <td>${escapeHtml(r.attendance_date)}</td>
            <td>${escapeHtml(r.attendance_time)}</td>
            <td><strong>${escapeHtml(r.student_id)}</strong></td>
            <td>${escapeHtml(r.student_name)}</td>
            <td>${escapeHtml(r.department)}</td>
            <td>${escapeHtml(r.mentor_name || '—')}</td>
            <td><span class="pill ${r.status === 'Present' ? 'ok' : 'warn'}">${escapeHtml(r.status)}</span></td>
            <td>${r.recognition_confidence != null ? Math.round(r.recognition_confidence * 100) + '%' : '—'}</td>
            <td>${escapeHtml(r.source)}</td>
            <td>${renderNotifCell(r.latest_notification)}</td>
          </tr>`
          )
          .join('');
      }
    }

    if (role === 'admin') {
      await loadLiveTodayFeed();
    }
  }

  async function loadLiveTodayFeed() {
    const today = getLocalDateString();
    const data = await apiGet(`/api/attendance?date=${today}`);
    if (!data || !data.ok) return;
    const body = document.getElementById('liveAttendanceFeedBody');
    if (!body) return;
    const records = data.records || [];
    const visibleRecords = filterCleared('liveFeed', records);
    if (visibleRecords.length === 0) {
      const msg =
        records.length > 0 && clearedSets.liveFeed.size > 0
          ? 'Live feed cleared — awaiting new detections (click Show All to view earlier records).'
          : `No attendance recorded yet today (${today}).`;
      body.innerHTML = `<tr><td colspan="4" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      return;
    }
    body.innerHTML = visibleRecords
      .map(
        (r) => `
      <tr>
        <td><strong>${escapeHtml(r.student_id)}</strong></td>
        <td>${escapeHtml(r.student_name)}</td>
        <td>${escapeHtml(r.attendance_time)}</td>
        <td><span class="pill ok">${escapeHtml(r.status)}</span></td>
      </tr>`
      )
      .join('');
  }

  function renderNotificationsTables() {
    const filterVal = document.getElementById('notifStatusFilter')?.value || '';
    const visibleAll = filterCleared('notifications', cachedNotifications);
    const filtered = filterVal
      ? visibleAll.filter((n) => n.delivery_status === filterVal)
      : visibleAll;

    const tbody = document.getElementById('notificationsTableBody');
    if (tbody) {
      if (filtered.length === 0) {
        const msg =
          cachedNotifications.length > 0 && clearedSets.notifications.size > 0
            ? 'Cleared — newly sent notifications will appear here (click Show All to view earlier records).'
            : 'No notifications stored yet.';
        tbody.innerHTML = `<tr><td colspan="7" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      } else {
        tbody.innerHTML = filtered
          .map((n) => {
            const ackBtn =
              n.delivery_status !== 'Acknowledged'
                ? `<button type="button" class="btn btn-sm btn-success" onclick="window.HostelDashboard.acknowledgeNotif(${n.id})">Acknowledge</button>`
                : `<span style="color: var(--muted); font-size: 0.8rem;">Done</span>`;
            return `
            <tr>
              <td>${escapeHtml((n.timestamp || '').replace('T', ' ').slice(0, 19))}</td>
              <td><strong>${escapeHtml(n.recipient)}</strong></td>
              <td>${escapeHtml(n.recipient_role || '—')}</td>
              <td>${escapeHtml(n.channel)}</td>
              <td class="wrap-cell">${escapeHtml(n.message)}</td>
              <td><span class="pill ${n.delivery_status === 'Acknowledged' ? 'ok' : 'warn'}">${escapeHtml(n.delivery_status)}</span></td>
              <td>${ackBtn}</td>
            </tr>`;
          })
          .join('');
      }
    }

    if (role === 'student') {
      const recentBody = document.getElementById('studentRecentNotifsBody');
      if (recentBody) {
        const recent = visibleAll.slice(0, 5);
        if (recent.length === 0) {
          const msg =
            cachedNotifications.length > 0 && clearedSets.notifications.size > 0
              ? 'Cleared — click Refresh to reload from database.'
              : 'No notifications received yet.';
          recentBody.innerHTML = `<tr><td colspan="6" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
        } else {
          recentBody.innerHTML = recent
            .map((n) => {
              const ackBtn =
                n.delivery_status !== 'Acknowledged'
                  ? `<button type="button" class="btn btn-sm btn-success" onclick="window.HostelDashboard.acknowledgeNotif(${n.id})">Acknowledge</button>`
                  : `<span style="color: var(--muted); font-size: 0.8rem;">Done</span>`;
              return `
              <tr>
                <td>${escapeHtml((n.timestamp || '').replace('T', ' ').slice(0, 19))}</td>
                <td>${escapeHtml(n.recipient_role || 'student')}</td>
                <td>${escapeHtml(n.channel)}</td>
                <td class="wrap-cell">${escapeHtml(n.message)}</td>
                <td><span class="pill ${n.delivery_status === 'Acknowledged' ? 'ok' : 'warn'}">${escapeHtml(n.delivery_status)}</span></td>
                <td>${ackBtn}</td>
              </tr>`;
            })
            .join('');
        }
      }
    }
  }

  async function loadNotifications() {
    const data = await apiGet('/api/notifications');
    if (!data || !data.ok) return;
    cachedNotifications = data.notifications || [];
    cachedLivePresent = data.live_present || null;
    renderNotificationsTables();
  }

  async function loadReminders() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/reminders');
    if (!data || !data.ok) return;
    const s = data.settings;
    document.getElementById('remTimeInput').value = s.reminder_time || '21:00';
    document.getElementById('remCutoffInput').value = s.cutoff_time || '22:00';
    document.getElementById('remIntervalInput').value = s.interval_minutes || 15;
    document.getElementById('remAutoNotifySelect').value = s.auto_notify_absent ? 'true' : 'false';
  }

  async function loadHardwareLogs() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/hardware/logs');
    if (!data || !data.ok) return;
    const tbody = document.getElementById('hardwareLogsBody');
    if (!tbody) return;
    const allLogs = data.logs || [];
    const logs = filterCleared('hardware', allLogs);
    if (logs.length === 0) {
      const msg =
        allLogs.length > 0 && clearedSets.hardware.size > 0
          ? 'Cleared — new hardware events will appear here (click Show All to view earlier logs).'
          : 'No hardware logs recorded.';
      tbody.innerHTML = `<tr><td colspan="4" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      return;
    }
    tbody.innerHTML = logs
      .map(
        (l) => `
      <tr>
        <td>${escapeHtml((l.timestamp || '').replace('T', ' ').slice(0, 19))}</td>
        <td><strong>${escapeHtml(l.device_type)}</strong><br /><small style="color:var(--muted)">${escapeHtml(l.device_name)}</small></td>
        <td><span class="pill ${l.status === 'Connected' || l.status === 'Online' ? 'ok' : l.status === 'Error' ? 'err' : 'warn'}">${escapeHtml(l.status)}</span></td>
        <td class="wrap-cell">${escapeHtml(l.details || '')}</td>
      </tr>`
      )
      .join('');
  }

  async function loadActivityLogs() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/activity/logs');
    if (!data || !data.ok) return;
    const tbody = document.getElementById('activityLogsBody');
    if (!tbody) return;
    const allLogs = data.logs || [];
    const logs = filterCleared('activity', allLogs);
    if (logs.length === 0) {
      const msg =
        allLogs.length > 0 && clearedSets.activity.size > 0
          ? 'Cleared — new activity logs will appear here (click Show All to view earlier logs).'
          : 'No activity logs recorded.';
      tbody.innerHTML = `<tr><td colspan="5" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      return;
    }
    tbody.innerHTML = logs
      .map(
        (l) => `
      <tr>
        <td>${escapeHtml((l.timestamp || '').replace('T', ' ').slice(0, 19))}</td>
        <td>${escapeHtml(l.username || 'system')}</td>
        <td>${escapeHtml(l.role || '—')}</td>
        <td><strong>${escapeHtml(l.action)}</strong></td>
        <td class="wrap-cell">${escapeHtml(l.details || '')}</td>
      </tr>`
      )
      .join('');
  }

  async function loadBackups() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/database/backups');
    if (!data || !data.ok) return;
    const tbody = document.getElementById('backupsTableBody');
    if (!tbody) return;
    const allBackups = data.backups || [];
    const backups = filterCleared('backups', allBackups, 'filename');
    if (backups.length === 0) {
      const msg =
        allBackups.length > 0 && clearedSets.backups.size > 0
          ? 'Cleared — newly created backups will appear here (click Show All to view earlier backups).'
          : 'No backups created yet.';
      tbody.innerHTML = `<tr><td colspan="3" style="color: var(--muted);">${escapeHtml(msg)}</td></tr>`;
      return;
    }
    tbody.innerHTML = backups
      .map(
        (b) => `
      <tr>
        <td>${escapeHtml(b.filename)}</td>
        <td>${Math.round((b.size_bytes || 0) / 1024)} KB</td>
        <td>${escapeHtml((b.modified_at || '').replace('T', ' ').slice(0, 19))}</td>
      </tr>`
      )
      .join('');
  }

  async function loadDemoTimeline() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/demo/timeline');
    if (!data || !data.ok) return;

    const stageGrid = document.getElementById('timelineStageGrid');
    if (stageGrid) {
      stageGrid.innerHTML = (data.stages || [])
        .map(
          (st) => `
        <div class="stage-card ${st.done ? 'done' : ''}">
          <div class="stage-top">
            <span class="stage-step">Step ${st.step}</span>
            <span class="pill ${st.done ? 'ok' : 'warn'}" style="font-size: 0.72rem; padding: 2px 8px;">${st.done ? 'Verified' : 'Pending'}</span>
          </div>
          <strong>${escapeHtml(st.title)}</strong>
          <small style="color: var(--muted);">${escapeHtml(st.detail)}</small>
        </div>`
        )
        .join('');
    }

    const listEl = document.getElementById('demoTimelineList');
    if (listEl) {
      const allEvents = data.events || [];
      const visible = filterCleared('timeline', allEvents);
      if (visible.length === 0) {
        const msg =
          allEvents.length > 0 && clearedSets.timeline.size > 0
            ? 'Cleared — click Refresh to reload full demo timeline from database.'
            : 'No timeline events recorded yet.';
        listEl.innerHTML = `<div style="color: var(--muted);">${escapeHtml(msg)}</div>`;
        return;
      }
      listEl.innerHTML = visible
        .map(
          (ev) => `
        <div class="timeline-item">
          <span class="timeline-dot ${escapeHtml(ev.badge || 'ok')}"></span>
          <div class="timeline-head">
            <div class="controls-row" style="gap: 8px;">
              <span class="pill" style="font-size: 0.72rem; padding: 2px 8px;">${escapeHtml(ev.category)}</span>
              <strong>${escapeHtml(ev.title)}</strong>
            </div>
            <span class="pill ${escapeHtml(ev.badge || 'ok')}" style="font-size: 0.75rem; padding: 2px 9px;">${escapeHtml(ev.status)}</span>
          </div>
          <div class="timeline-desc">${escapeHtml(ev.description)}</div>
          <div class="timeline-meta">
            <span>Time: ${escapeHtml((ev.timestamp || '').replace('T', ' ').slice(0, 19))}</span>
            <span>Actor / Source: ${escapeHtml(ev.actor || 'system')}</span>
          </div>
        </div>`
        )
        .join('');
    }
  }

  function exportAttendanceCsv() {
    if (!cachedAttendance || cachedAttendance.length === 0) return;
    const headers = ['Date', 'Time', 'Student ID', 'Name', 'Department', 'Mentor', 'Status', 'Confidence', 'Source'];
    const rows = cachedAttendance.map((r) => [
      r.attendance_date,
      r.attendance_time,
      r.student_id || '',
      r.student_name || '',
      r.department || '',
      r.mentor_name || '',
      r.status,
      r.recognition_confidence != null ? Math.round(r.recognition_confidence * 100) + '%' : '',
      r.source
    ]);
    const csv = [headers, ...rows]
      .map((line) => line.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(','))
      .join('\n');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `attendance_${getLocalDateString()}.csv`;
    a.click();
  }

  // Admin Forms & Event Handlers
  if (role === 'admin') {
    document.getElementById('createStudentForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      setStatus('createStudentMsg', 'Saving...');
      const payload = {
        student_id: document.getElementById('stuIdInput').value.trim(),
        name: document.getElementById('stuNameInput').value.trim(),
        department: document.getElementById('stuDeptInput').value.trim(),
        room_number: document.getElementById('stuRoomInput').value.trim(),
        mentor_id: document.getElementById('stuMentorSelect').value || null,
        phone: document.getElementById('stuPhoneInput').value.trim(),
        username: document.getElementById('stuUsernameInput').value.trim(),
        password: document.getElementById('stuPasswordInput').value || undefined
      };
      const res = await fetch('/api/students', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        e.target.reset();
        preferredFaceStudentId = data.student.student_id;
        setStatus('createStudentMsg', `Student ${data.student.student_id} saved permanently to SQLite.`, 'ok');
        broadcastRealtime('student_created');
        loadAll();
      } else {
        setStatus('createStudentMsg', data.error || 'Error saving student', 'err');
      }
    });

    document.getElementById('cancelEditStuBtn')?.addEventListener('click', () => {
      document.getElementById('editStudentPanel')?.classList.add('hidden');
      setStatus('editStudentMsg', '');
    });

    document.getElementById('editStudentForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const dbId = document.getElementById('editStuDbId')?.value;
      if (!dbId) return;
      setStatus('editStudentMsg', 'Updating student in SQLite...');
      const payload = {
        name: document.getElementById('editStuName').value.trim(),
        department: document.getElementById('editStuDept').value.trim(),
        room_number: document.getElementById('editStuRoom').value.trim(),
        phone: document.getElementById('editStuPhone').value.trim(),
        mentor_id: document.getElementById('editStuMentorSelect').value || null,
        password: document.getElementById('editStuPassword').value || undefined
      };
      const res = await fetch(`/api/students/${dbId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        document.getElementById('editStuPassword').value = '';
        setStatus('editStudentMsg', `Updated student ${data.student.student_id} in SQLite.`, 'ok');
        await loadAll();
        setTimeout(() => {
          document.getElementById('editStudentPanel')?.classList.add('hidden');
          setStatus('editStudentMsg', '');
        }, 1000);
      } else {
        setStatus('editStudentMsg', data.error || 'Failed to update student', 'err');
      }
    });

    document.getElementById('createMentorForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      setStatus('createMentorMsg', 'Saving...');
      const payload = {
        mentor_code: document.getElementById('mntCodeInput').value.trim(),
        name: document.getElementById('mntNameInput').value.trim(),
        department: document.getElementById('mntDeptInput').value.trim(),
        phone: document.getElementById('mntPhoneInput').value.trim(),
        username: document.getElementById('mntUserInput').value.trim(),
        password: document.getElementById('mntPassInput').value || undefined
      };
      const res = await fetch('/api/mentors', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        e.target.reset();
        setStatus('createMentorMsg', `Mentor ${data.mentor.mentor_code} saved to SQLite.`, 'ok');
        loadAll();
      } else {
        setStatus('createMentorMsg', data.error || 'Error saving mentor', 'err');
      }
    });

    document.getElementById('captureFromLiveBtn')?.addEventListener('click', async () => {
      if (!window.HostelCamera) return;
      const blob = await window.HostelCamera.captureFrameBlob();
      if (!blob) {
        setStatus('faceRegisterMsg', 'Start the Live Camera first to capture a frame, or upload a photo file.', 'err');
        return;
      }
      capturedFaceBlob = blob;
      const preview = document.getElementById('faceCapturePreview');
      preview.src = URL.createObjectURL(blob);
      document.getElementById('faceCapturePreviewWrap').classList.remove('hidden');
      setStatus('faceRegisterMsg', 'Live camera frame captured. Click "Encrypt & Save Face" to register.', 'ok');
    });

    document.getElementById('registerFaceForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const studentId = document.getElementById('faceStudentSelect').value;
      const fileInput = document.getElementById('faceFileInput');
      const file = fileInput.files[0] || capturedFaceBlob;
      if (!studentId || !file) {
        setStatus('faceRegisterMsg', 'Select a student and provide or capture a face photo.', 'err');
        return;
      }
      setStatus('faceRegisterMsg', 'Detecting face and encrypting descriptor...');
      const form = new FormData();
      form.append('student_id', studentId);
      form.append('image', file, 'face.jpg');

      const res = await fetch('/api/faces/register', { method: 'POST', body: form });
      const data = await res.json();
      if (data.ok) {
        capturedFaceBlob = null;
        fileInput.value = '';
        document.getElementById('faceCapturePreviewWrap').classList.add('hidden');
        setStatus('faceRegisterMsg', `Encrypted face ${data.face.face_identifier} saved for ${data.face.student_id}.`, 'ok');
        loadAll();
      } else {
        setStatus('faceRegisterMsg', data.error || 'Face registration failed', 'err');
      }
    });

    const notifModeSelect = document.getElementById('notifDemoMode');
    const syncDemoTargetInputs = () => {
      const modeVal = notifModeSelect?.value || '';
      document.getElementById('notifStudentWrap')?.classList.toggle('hidden', modeVal !== 'selected_student');
      document.getElementById('notifMentorWrap')?.classList.toggle('hidden', modeVal !== 'selected_mentor');
    };
    notifModeSelect?.addEventListener('change', syncDemoTargetInputs);
    syncDemoTargetInputs();

    document.getElementById('notificationDemoForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if ('Notification' in window && Notification.permission === 'default') {
        Notification.requestPermission().then(syncDesktopNotifButton).catch(() => {});
      }
      setStatus('notifDemoMsg', 'Running notification demo & persisting to SQLite...');
      const payload = {
        mode: notifModeSelect.value,
        student_id: document.getElementById('notifStudentSelect')?.value || '',
        mentor_id: document.getElementById('notifMentorSelect')?.value || '',
        channel: document.getElementById('notifDemoChannel').value,
        message: document.getElementById('notifDemoMessage').value.trim()
      };
      const res = await fetch('/api/notifications/demo', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        const createdList = data.notifications || [];
        const adminVisible = createdList.filter(
          (n) => n.recipient_role === role || n.recipient_role === 'broadcast'
        );
        const hiddenCount = createdList.length - adminVisible.length;
        const summaryNote = hiddenCount > 0
          ? ` (${adminVisible.length} shown in Admin; ${hiddenCount} routed privately to Student/Mentor only.)`
          : '';
        setStatus('notifDemoMsg', `Stored ${data.count} notification(s) permanently in SQLite.${summaryNote}`, 'ok');
        adminVisible.slice(0, 3).forEach((n) => popOutNotification(n, true));
        broadcastRealtime('notification_demo');
        await loadAll();
      } else {
        setStatus('notifDemoMsg', data.error || 'Demo failed', 'err');
      }
    });

    document.getElementById('reminderSettingsForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const payload = {
        reminder_time: document.getElementById('remTimeInput').value,
        cutoff_time: document.getElementById('remCutoffInput').value,
        interval_minutes: Number(document.getElementById('remIntervalInput').value),
        auto_notify_absent: document.getElementById('remAutoNotifySelect').value === 'true'
      };
      const res = await fetch('/api/reminders', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        setStatus('remSettingsMsg', 'Reminder settings saved to SQLite.', 'ok');
        loadActivityLogs();
      } else {
        setStatus('remSettingsMsg', data.error || 'Failed to save', 'err');
      }
    });

    document.getElementById('testEsp32Btn')?.addEventListener('click', async () => {
      await fetch('/api/hardware/esp32/heartbeat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          device_name: 'Hostel-Gate-ESP32-01',
          status: 'Connected',
          details: 'Manual ESP32 status check succeeded and logged to Hardware_Logs.'
        })
      });
      loadHardwareLogs();
    });

    document.getElementById('backupDbBtn')?.addEventListener('click', async () => {
      setStatus('backupStatusMsg', 'Creating SQLite backup...');
      const res = await fetch('/api/database/backup', { method: 'POST' });
      const data = await res.json();
      if (data.ok) {
        setStatus('backupStatusMsg', `Backup created: ${data.filename} (${Math.round(data.size_bytes / 1024)} KB)`, 'ok');
        loadBackups();
        loadActivityLogs();
      } else {
        setStatus('backupStatusMsg', data.error || 'Backup failed', 'err');
      }
    });
  }

  // Mentor Reminder Form & Filters
  if (role === 'mentor') {
    document.getElementById('mentorSearchInput')?.addEventListener('input', renderStudentsTable);
    document.getElementById('mentorStatusFilter')?.addEventListener('change', renderStudentsTable);

    const mMode = document.getElementById('mentorNotifyMode');
    mMode?.addEventListener('change', () => {
      document.getElementById('mentorNotifyStudentWrap').classList.toggle('hidden', mMode.value !== 'selected_student');
    });

    document.getElementById('mentorNotifyForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      setStatus('mentorNotifyMsg', 'Sending & saving reminder to SQLite...');
      const payload = {
        mode: mMode.value,
        student_id: document.getElementById('mentorNotifyStudentSelect').value,
        channel: document.getElementById('mentorNotifyChannel').value,
        message: document.getElementById('mentorNotifyMessage').value.trim()
      };
      const res = await fetch('/api/mentor/notify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        document.getElementById('mentorNotifyMessage').value = '';
        setStatus('mentorNotifyMsg', `Sent & stored ${data.count} notification(s) in SQLite.`, 'ok');
        loadAll();
      } else {
        setStatus('mentorNotifyMsg', data.error || 'Failed to send reminder', 'err');
      }
    });
  }

  if (role === 'student') {
    document.getElementById('spResetFormBtn')?.addEventListener('click', () => {
      syncStudentEditForm(true);
      const pwEl = document.getElementById('spEditPassword');
      if (pwEl) pwEl.value = '';
      setStatus('studentProfileEditMsg', '');
    });

    document.getElementById('studentProfileEditForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      setStatus('studentProfileEditMsg', 'Saving profile options to SQLite...');
      const payload = {
        name: document.getElementById('spEditName')?.value.trim(),
        room_number: document.getElementById('spEditRoom')?.value.trim(),
        phone: document.getElementById('spEditPhone')?.value.trim(),
        email: document.getElementById('spEditEmail')?.value.trim(),
        password: document.getElementById('spEditPassword')?.value || undefined
      };
      const res = await fetch('/api/student/profile', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.ok) {
        const pwEl = document.getElementById('spEditPassword');
        if (pwEl) pwEl.value = '';
        setStatus('studentProfileEditMsg', 'Saved your changes permanently in SQLite.', 'ok');
        await loadSummary();
        syncStudentEditForm(true);
      } else {
        setStatus('studentProfileEditMsg', data.error || 'Failed to update profile', 'err');
      }
    });
  }

  // Attendance & Notification Filters + CSV Export
  document.getElementById('attFilterBtn')?.addEventListener('click', () => {
    clearedSets.attendance.clear();
    loadAttendance();
  });
  document.getElementById('attClearBtn')?.addEventListener('click', () => {
    clearedSets.attendance.clear();
    clearInputs('attFilterDate', 'attFilterStudent', 'attFilterStatus');
    loadAttendance();
  });
  document.getElementById('exportAttCsvBtn')?.addEventListener('click', exportAttendanceCsv);
  document.getElementById('notifStatusFilter')?.addEventListener('change', () => {
    clearedSets.notifications.clear();
    renderNotificationsTables();
  });

  // Refresh buttons ONLY reload fresh data from SQLite; Clear buttons ONLY clear UI/inputs/rows
  bindRefreshButton('refreshLiveFeedBtn', 'liveFeed', loadLiveTodayFeed);
  bindClearButton('clearLiveFeedBtn', () => {
    markSectionCleared('liveFeed');
    clearTableBody('liveAttendanceFeedBody', 4, 'Cleared — click Refresh to reload from database.');
    window.HostelCamera?.clearRecognitionState?.();
  });

  bindRefreshButton('refreshStudentsBtn', 'students', async () =>
    Promise.all([loadStudents(), loadNotifications()])
  );
  bindClearButton('clearStudentsBtn', () => {
    markSectionCleared('students');
    clearForms('createStudentForm', 'editStudentForm');
    document.getElementById('editStudentPanel')?.classList.add('hidden');
    clearTableBody('studentsTableBody', 12, 'Cleared — click Refresh to reload from database.');
    setStatus('createStudentMsg', '');
    setStatus('editStudentMsg', '');
  });

  bindRefreshButton('refreshMentorsBtn', 'mentors', async () =>
    Promise.all([loadMentors(), loadNotifications()])
  );
  bindClearButton('clearMentorsBtn', () => {
    markSectionCleared('mentors');
    clearForms('createMentorForm');
    clearTableBody('mentorsTableBody', 7, 'Cleared — click Refresh to reload from database.');
    setStatus('createMentorMsg', '');
  });

  bindRefreshButton('refreshMentorStudentsBtn', 'students', async () =>
    Promise.all([loadStudents(), loadNotifications()])
  );
  bindClearButton('clearMentorStudentsBtn', () => {
    markSectionCleared('students');
    clearForms('mentorNotifyForm');
    document.getElementById('mentorNotifyStudentWrap')?.classList.remove('hidden');
    clearInputs('mentorSearchInput', 'mentorStatusFilter');
    clearTableBody('studentsTableBody', 9, 'Cleared — click Refresh to reload from database.');
    setStatus('mentorNotifyMsg', '');
  });

  bindRefreshButton('refreshStudentProfileBtn', 'notifications', async () => {
    await Promise.all([loadSummary(), loadNotifications()]);
    syncStudentEditForm(true);
  });
  bindClearButton('clearStudentProfileBtn', () => {
    ['spId', 'spName', 'spDept', 'spRoom', 'spPhone', 'spUsername', 'spEmail', 'spFace', 'spMentor', 'spMentorContact', 'ssRemTime', 'ssCutoffTime', 'ssLastCheckin', 'ssUnread'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.textContent = '—';
    });
    clearForms('studentProfileEditForm');
    setStatus('studentProfileEditMsg', '');
  });

  bindRefreshButton('refreshStudentRecentNotifsBtn', 'notifications', loadNotifications);
  bindClearButton('clearStudentRecentNotifsBtn', () => {
    markSectionCleared('notifications');
    clearTableBody('studentRecentNotifsBody', 6, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshStudentAttBtn', 'attendance', loadAttendance);
  bindClearButton('clearStudentAttBtn', () => {
    markSectionCleared('attendance');
    clearInputs('attFilterDate', 'attFilterStatus');
    clearTableBody('attendanceTableBody', 9, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshAttendanceBtn', 'attendance', loadAttendance);
  bindClearButton('clearAttendanceBtn', () => {
    markSectionCleared('attendance');
    clearInputs('attFilterDate', 'attFilterStudent', 'attFilterStatus');
    clearTableBody('attendanceTableBody', 10, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshFacesBtn', 'faces', loadFaces);
  bindClearButton('clearFacesBtn', () => {
    markSectionCleared('faces');
    capturedFaceBlob = null;
    clearForms('registerFaceForm');
    clearInputs('faceFileInput', 'faceStudentSelect');
    document.getElementById('faceCapturePreviewWrap')?.classList.add('hidden');
    setStatus('faceRegisterMsg', '');
    clearTableBody('facesTableBody', 6, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshNotifsBtn', 'notifications', async () =>
    Promise.all([loadNotifications(), loadStudents()])
  );
  bindClearButton('clearNotifsBtn', () => {
    markSectionCleared('notifications');
    clearForms('notificationDemoForm', 'mentorNotifyForm');
    document.getElementById('notifStudentWrap')?.classList.add('hidden');
    document.getElementById('notifMentorWrap')?.classList.add('hidden');
    clearInputs('notifStatusFilter');
    setStatus('notifDemoMsg', '');
    setStatus('mentorNotifyMsg', '');
    clearTableBody('notificationsTableBody', 7, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshHardwareBtn', 'hardware', loadHardwareLogs);
  bindClearButton('clearHardwareBtn', () => {
    markSectionCleared('hardware');
    clearTableBody('hardwareLogsBody', 4, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshBackupsBtn', 'backups', loadBackups);
  bindClearButton('clearBackupsBtn', () => {
    markSectionCleared('backups', 'filename');
    setStatus('backupStatusMsg', '');
    clearTableBody('backupsTableBody', 3, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshActivityBtn', 'activity', loadActivityLogs);
  bindClearButton('clearActivityBtn', () => {
    markSectionCleared('activity');
    clearTableBody('activityLogsBody', 5, 'Cleared — click Refresh to reload from database.');
  });

  bindRefreshButton('refreshTimelineBtn', 'timeline', loadDemoTimeline);
  bindClearButton('clearTimelineBtn', () => {
    markSectionCleared('timeline');
    const listEl = document.getElementById('demoTimelineList');
    if (listEl) {
      listEl.innerHTML = `<div style="color: var(--muted);">Cleared — click Refresh to reload full demo timeline from database.</div>`;
    }
  });

  document.getElementById('timelineRunDemoBtn')?.addEventListener('click', async () => {
    const res = await fetch('/api/notifications/demo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        mode: 'custom',
        channel: 'simulated_sms',
        message: `Judge Demo Broadcast at ${new Date().toLocaleTimeString()} — Pop-out & SQLite verification`
      })
    });
    const data = await res.json();
    if (data.ok) {
      (data.notifications || []).slice(0, 2).forEach((n) => popOutNotification(n, true));
      await loadAll();
    }
  });

  function renderFastForwardSim(sim) {
    if (!sim) return;
    const clockEl = document.getElementById('ffClockDisplay');
    const phaseEl = document.getElementById('ffPhaseText');
    const slotBar = document.getElementById('ffSlotBar');
    const stepBtn = document.getElementById('ffStepBtn');
    if (clockEl) clockEl.textContent = sim.current_label || 'Ready (8:30 PM)';
    if (phaseEl) phaseEl.textContent = sim.status_title || '';
    if (stepBtn) {
      stepBtn.disabled = Boolean(sim.is_complete);
      stepBtn.textContent = sim.is_complete ? 'Cutoff 9:00 PM Reached' : 'Fast-Forward +5 Min';
    }
    if (slotBar) {
      slotBar.innerHTML = (sim.slots || [])
        .map(
          (sl) => `
          <button type="button" class="ff-slot-btn ${sl.active ? 'active' : sl.done ? 'done' : ''}" data-ff-step="${sl.index}">
            <span>${escapeHtml(sl.label)}</span>
            <small>${sl.mins_left === 0 ? 'Cutoff' : `${sl.mins_left}m left`}</small>
          </button>`
        )
        .join('');
      slotBar.querySelectorAll('[data-ff-step]').forEach((b) => {
        b.addEventListener('click', () => {
          stopFfAutoPlay();
          runFastForwardStep('jump', Number(b.dataset.ffStep));
        });
      });
    }

    const runtimeEl = document.getElementById('ffRuntimeLine');
    if (runtimeEl) {
      runtimeEl.innerHTML = (sim.slots || [])
        .map((sl) => {
          const run = sl.run || null;
          const dotCls = sl.active ? 'warn' : sl.done ? 'ok' : '';
          const badgeCls = sl.active ? 'warn' : sl.done ? 'ok' : '';
          const statusLabel = sl.active
            ? 'Active Interval'
            : sl.done
            ? 'Completed'
            : 'Scheduled';
          const desc = run ? run.summary : sl.scheduled_detail || '';
          const metaRight = run
            ? `Present: ${run.present_count} • Absent: ${run.absent_count} • ${run.alerts_dispatched} role alerts • Executed at ${run.executed_at}`
            : sl.mins_left === 0
            ? 'Final Curfew Cutoff (21:00)'
            : `${sl.mins_left} min(s) before 9:00 PM cutoff`;
          return `
            <div class="timeline-item" style="${sl.active ? 'border-color: rgba(59, 130, 246, 0.75);' : sl.done ? 'border-color: rgba(34, 197, 94, 0.4);' : ''}">
              <span class="timeline-dot ${dotCls}"></span>
              <div class="timeline-head">
                <div class="controls-row" style="gap: 8px;">
                  <span class="pill ${badgeCls}" style="font-size: 0.74rem; padding: 2px 9px;">${escapeHtml(sl.label)} (${escapeHtml(sl.time_24h)})</span>
                  <strong>${escapeHtml(sl.phase)}</strong>
                </div>
                <span class="pill ${badgeCls}" style="font-size: 0.74rem; padding: 2px 9px;">${statusLabel}</span>
              </div>
              <div class="timeline-desc">${escapeHtml(desc)}</div>
              <div class="timeline-meta">
                <span>${escapeHtml(metaRight)}</span>
              </div>
            </div>`;
        })
        .join('');
    }
  }

  function stopFfAutoPlay() {
    if (ffAutoTimer) {
      clearTimeout(ffAutoTimer);
      clearInterval(ffAutoTimer);
      ffAutoTimer = null;
    }
    const autoBtn = document.getElementById('ffAutoPlayBtn');
    if (autoBtn) {
      autoBtn.textContent = 'Auto-Play 2s/Step (8:30 → 9:00)';
      autoBtn.className = 'btn btn-success';
    }
  }

  async function loadFastForwardState() {
    if (role !== 'admin') return;
    const data = await apiGet('/api/demo/fast-forward');
    if (data && data.ok) {
      renderFastForwardSim(data.sim);
    }
  }

  async function runFastForwardStep(action = 'step', stepIndex = null, isFastAuto = false) {
    if (role !== 'admin') return null;
    if ('Notification' in window && Notification.permission === 'default') {
      Notification.requestPermission().then(syncDesktopNotifButton).catch(() => {});
    }
    const body = { action };
    if (stepIndex !== null) body.step_index = stepIndex;
    const res = await fetch('/api/demo/fast-forward', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const data = await res.json();
    if (!data || !data.ok) {
      setStatus('ffStatusMsg', (data && data.error) || 'Fast-forward failed', 'err');
      return null;
    }
    renderFastForwardSim(data.sim);
    if (action === 'reset') {
      if (!isFastAuto) stopFfAutoPlay();
      setStatus('ffStatusMsg', 'Clock reset to 8:30 PM start. Click "Auto-Play 2s/Step" or "Fast-Forward +5 Min".', 'ok');
    } else {
      const sim = data.sim || {};
      setStatus(
        'ffStatusMsg',
        `${sim.current_label}: ${sim.status_title} • Present: ${data.present_count ?? 0}, Absent: ${data.absent_count ?? 0}. Role-isolated alerts popping out now!`,
        'ok'
      );
      (data.notifications || []).forEach((n) => {
        if (n.id > lastPolledNotifId && (n.recipient_role === role || n.recipient_role === 'broadcast')) {
          lastPolledNotifId = n.id;
        }
        if (n.recipient_role === role || n.recipient_role === 'broadcast') {
          popOutNotification(n, true);
        }
      });
      broadcastRealtime('fast_forward');
      if (isFastAuto) {
        Promise.all([loadNotifications(), loadDemoTimeline(), loadSummary()]).catch(() => {});
      } else {
        await loadAll();
      }
    }
    return data;
  }

  document.getElementById('openFastForwardTabBtn')?.addEventListener('click', () => {
    activateTab('tab-timeline');
  });
  document.getElementById('ffStepBtn')?.addEventListener('click', () => {
    stopFfAutoPlay();
    runFastForwardStep('step');
  });
  document.getElementById('ffResetBtn')?.addEventListener('click', () => {
    stopFfAutoPlay();
    runFastForwardStep('reset');
  });
  document.getElementById('ffAutoPlayBtn')?.addEventListener('click', async () => {
    if (ffAutoTimer) {
      stopFfAutoPlay();
      return;
    }
    const autoBtn = document.getElementById('ffAutoPlayBtn');
    if (autoBtn) {
      autoBtn.textContent = 'Pause Auto-Play';
      autoBtn.className = 'btn btn-danger';
    }
    ffAutoTimer = true;
    const curState = await apiGet('/api/demo/fast-forward');
    if (!ffAutoTimer) return;
    if (curState && curState.ok && curState.sim && curState.sim.is_complete) {
      await runFastForwardStep('reset', null, true);
    }

    const tickNext = async () => {
      if (!ffAutoTimer) return;
      const stepRes = await runFastForwardStep('step', null, true);
      if (!ffAutoTimer) return;
      if (!stepRes || !stepRes.sim || stepRes.sim.is_complete) {
        stopFfAutoPlay();
        await loadAll();
        return;
      }
      ffAutoTimer = setTimeout(tickNext, 2000);
    };

    tickNext();
  });

  document.getElementById('toggleStuFoldersBtn')?.addEventListener('click', () => {
    const grid = document.getElementById('studentFoldersGrid');
    const btn = document.getElementById('toggleStuFoldersBtn');
    if (!grid || !btn) return;
    const isHidden = grid.classList.toggle('hidden');
    btn.textContent = isHidden ? 'Open Folder' : 'Collapse Folder';
  });
  document.getElementById('toggleAdminFoldersBtn')?.addEventListener('click', () => {
    const grid = document.getElementById('adminStudentFoldersGrid');
    const btn = document.getElementById('toggleAdminFoldersBtn');
    if (!grid || !btn) return;
    const isHidden = grid.classList.toggle('hidden');
    btn.textContent = isHidden ? 'Open Folder' : 'Collapse Folder';
  });
  bindRefreshButton('refreshStudentFoldersBtn', null, loadStudentFolders);

  async function loadAll() {
    await Promise.all([
      loadSummary(),
      loadStudents(),
      loadStudentFolders(),
      loadMentors(),
      loadFaces(),
      loadAttendance(),
      loadNotifications(),
      loadReminders(),
      loadHardwareLogs(),
      loadActivityLogs(),
      loadBackups(),
      loadDemoTimeline(),
      loadFastForwardState()
    ]);
  }

  window.HostelDashboard = {
    loadAll,
    onLiveRecognition(primaryItem) {
      if (primaryItem && primaryItem.attendance_id !== undefined) {
        clearedSets.liveFeed.delete(primaryItem.attendance_id);
        clearedSets.attendance.delete(primaryItem.attendance_id);
      }
      broadcastRealtime('camera_present');
      return Promise.all([loadSummary(), loadStudents(), loadMentors(), loadAttendance(), loadActivityLogs(), loadDemoTimeline()]);
    },
    async refreshAfterAttendance() {
      await Promise.all([loadSummary(), loadStudents(), loadMentors(), loadAttendance(), loadActivityLogs(), loadDemoTimeline()]);
    },
    quickAlertStudent(studentId) {
      activateTab('tab-notifications');
      const modeEl = document.getElementById('notifDemoMode');
      const stuEl = document.getElementById('notifStudentSelect');
      const wrapEl = document.getElementById('notifStudentWrap');
      if (modeEl) modeEl.value = 'selected_student';
      if (wrapEl) wrapEl.classList.remove('hidden');
      if (stuEl) stuEl.value = studentId;
      document.getElementById('notifDemoMessage')?.focus();
    },
    quickMentorRemind(studentId) {
      const modeEl = document.getElementById('mentorNotifyMode');
      const stuEl = document.getElementById('mentorNotifyStudentSelect');
      const wrapEl = document.getElementById('mentorNotifyStudentWrap');
      if (modeEl) modeEl.value = 'selected_student';
      if (wrapEl) wrapEl.classList.remove('hidden');
      if (stuEl) stuEl.value = studentId;
      document.getElementById('mentorNotifyMessage')?.focus();
    },
    async acknowledgeNotif(notifId) {
      const res = await fetch(`/api/notifications/${notifId}/acknowledge`, { method: 'POST' });
      const data = await res.json();
      if (data.ok) {
        await loadAll();
      }
    },
    async deleteStudent(id, code) {
      if (!confirm(`Delete student ${code} and all associated records?`)) return;
      await fetch(`/api/students/${id}`, { method: 'DELETE' });
      loadAll();
    },
    async markStudentPresent(studentId) {
      const res = await fetch('/api/attendance/manual', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ student_id: studentId, status: 'Present' })
      });
      const data = await res.json();
      if (data && data.ok) {
        broadcastRealtime('manual_present');
        await loadAll();
      }
    },
    editStudent(id) {
      const stu = cachedStudents.find((s) => s.id === id);
      if (!stu) return;
      const panel = document.getElementById('editStudentPanel');
      if (panel) panel.classList.remove('hidden');
      document.getElementById('editStuDbId').value = String(stu.id);
      document.getElementById('editStuIdLabel').textContent = stu.student_id || '';
      document.getElementById('editStuName').value = stu.name || '';
      document.getElementById('editStuDept').value = stu.department || '';
      document.getElementById('editStuRoom').value = stu.room_number || '';
      document.getElementById('editStuPhone').value = stu.phone || '';
      document.getElementById('editStuMentorSelect').value = stu.mentor_id ? String(stu.mentor_id) : '';
      document.getElementById('editStuPassword').value = '';
      setStatus('editStudentMsg', '');
      panel?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    },
    async deleteFace(id) {
      if (!confirm('Remove this face registration?')) return;
      await fetch(`/api/faces/${id}`, { method: 'DELETE' });
      loadAll();
    }
  };

  // ------------------------------------------------------------------
  // Real-Time Pop-Out Notifications (OS Desktop + In-App Floating Toast)
  // ------------------------------------------------------------------
  function getPoppedSet() {
    try {
      const raw = sessionStorage.getItem(`poppedNotifs_${username}`);
      return new Set(raw ? JSON.parse(raw) : []);
    } catch {
      return new Set();
    }
  }

  function savePoppedSet(setObj) {
    try {
      const arr = Array.from(setObj).slice(-100);
      sessionStorage.setItem(`poppedNotifs_${username}`, JSON.stringify(arr));
    } catch {
      // ignore storage failure
    }
  }

  function syncDesktopNotifButton() {
    const btn = document.getElementById('desktopNotifBtn');
    const txt = document.getElementById('desktopNotifBtnText');
    if (!btn || !txt) return;
    if (!('Notification' in window)) {
      btn.className = 'pill warn';
      txt.textContent = 'Pop-Out Unavailable';
      return;
    }
    if (Notification.permission === 'granted') {
      btn.className = 'pill ok';
      txt.textContent = 'Pop-Out Alerts: ON';
    } else if (Notification.permission === 'denied') {
      btn.className = 'pill err';
      txt.textContent = 'Pop-Out Blocked';
    } else {
      btn.className = 'pill warn';
      txt.textContent = 'Enable Pop-Out Alerts';
    }
  }

  function playNotifChime() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!notifAudioCtx) notifAudioCtx = new Ctx();
      if (notifAudioCtx.state === 'suspended') {
        notifAudioCtx.resume().catch(() => {});
      }
      const now = notifAudioCtx.currentTime;
      const osc = notifAudioCtx.createOscillator();
      const gain = notifAudioCtx.createGain();
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.setValueAtTime(880, now + 0.11);
      gain.gain.setValueAtTime(0.001, now);
      gain.gain.exponentialRampToValueAtTime(0.16, now + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
      osc.connect(gain);
      gain.connect(notifAudioCtx.destination);
      osc.start(now);
      osc.stop(now + 0.3);
    } catch {
      // ignore audio error before user gesture
    }
  }

  function isPresentNotification(n) {
    return (
      n &&
      (n.channel === 'camera_checkin' ||
        n.channel === 'attendance_system' ||
        String(n.message || '').includes('You are Present!'))
    );
  }

  let activePresentModalNotifId = null;
  function showStudentPresentPopup(n) {
    if (role !== 'student' || !n) return;
    const modal = document.getElementById('studentPresentModal');
    const bodyEl = document.getElementById('studentPresentBody');
    const metaEl = document.getElementById('studentPresentMeta');
    if (!modal || !bodyEl || !metaEl) return;
    activePresentModalNotifId = n.id;
    const ts = (n.timestamp || '').replace('T', ' ').slice(0, 19);
    bodyEl.textContent = n.message || 'You are Present! Your hostel attendance has been marked.';
    metaEl.textContent = `${n.recipient || ''} • Recorded at ${ts}`;
    modal.classList.remove('hidden');
  }

  document.getElementById('studentPresentCloseBtn')?.addEventListener('click', () => {
    document.getElementById('studentPresentModal')?.classList.add('hidden');
  });
  document.getElementById('studentPresentDismissBtn')?.addEventListener('click', () => {
    document.getElementById('studentPresentModal')?.classList.add('hidden');
  });
  document.getElementById('studentPresentAckBtn')?.addEventListener('click', async () => {
    const nid = activePresentModalNotifId;
    document.getElementById('studentPresentModal')?.classList.add('hidden');
    if (nid && !String(nid).startsWith('live-')) {
      await window.HostelDashboard.acknowledgeNotif(nid);
    }
  });

  function showPresentFolderToast(f) {
    const stack = document.getElementById('toastStack');
    if (!stack || !f) return;
    const card = document.createElement('div');
    card.className = 'toast-card present-toast';
    card.innerHTML = `
      <div class="toast-header">
        <span>&#9989; Student Marked Present</span>
        <button type="button" class="btn btn-sm toast-close-btn" style="padding: 2px 8px;">×</button>
      </div>
      <div class="toast-body"><strong>${escapeHtml(f.name)} (${escapeHtml(f.student_id)})</strong> just marked attendance as <strong>Present</strong>!</div>
      <div class="toast-meta">
        <span>Click to view their Student ID</span>
        <button type="button" class="btn btn-sm btn-success toast-open-folder-btn">Open ${escapeHtml(f.name)}</button>
      </div>
    `;
    card.querySelector('.toast-close-btn')?.addEventListener('click', () => card.remove());
    card.querySelector('.toast-open-folder-btn')?.addEventListener('click', () => {
      card.remove();
      switchStudentFolder(f.id);
    });
    while (stack.children.length >= 4) {
      stack.lastElementChild?.remove();
    }
    stack.prepend(card);
    setTimeout(() => {
      if (card.isConnected) card.remove();
    }, 14000);
  }

  function showInAppToast(n) {
    const stack = document.getElementById('toastStack');
    if (!stack) return;
    const card = document.createElement('div');
    const presentCls = isPresentNotification(n) ? ' present-toast' : '';
    card.className = `toast-card${presentCls}`;
    const ts = (n.timestamp || '').replace('T', ' ').slice(0, 19);
    const ackHtml =
      n.delivery_status !== 'Acknowledged' && !String(n.id).startsWith('live-')
        ? `<button type="button" class="btn btn-sm btn-success toast-ack-btn">Acknowledge</button>`
        : '';
    card.innerHTML = `
      <div class="toast-header">
        <span>${isPresentNotification(n) ? 'Attendance Marked — Present' : `Hostel Notification (${escapeHtml(n.channel || 'alert')})`}</span>
        <button type="button" class="btn btn-sm toast-close-btn" style="padding: 2px 8px;">×</button>
      </div>
      <div class="toast-body">${escapeHtml(n.message)}</div>
      <div class="toast-meta">
        <span>${escapeHtml(n.recipient || '')} • ${escapeHtml(ts)}</span>
        <div class="controls-row" style="gap: 6px;">${ackHtml}</div>
      </div>
    `;
    card.querySelector('.toast-close-btn')?.addEventListener('click', () => card.remove());
    card.querySelector('.toast-ack-btn')?.addEventListener('click', async () => {
      await window.HostelDashboard.acknowledgeNotif(n.id);
      card.remove();
    });
    while (stack.children.length >= 4) {
      stack.lastElementChild?.remove();
    }
    stack.prepend(card);
    setTimeout(() => {
      if (card.isConnected) card.remove();
    }, 12000);
  }

  function popOutNotification(n, forceToastOnlyIfAdmin = false) {
    if (!n || !n.id) return;
    const targetRole = n.recipient_role || '';
    if (targetRole !== role && targetRole !== 'broadcast') return;
    const popped = getPoppedSet();
    if (popped.has(n.id) && !forceToastOnlyIfAdmin) return;
    popped.add(n.id);
    savePoppedSet(popped);

    playNotifChime();
    showInAppToast(n);
    if (role === 'student' && isPresentNotification(n)) {
      showStudentPresentPopup(n);
    }

    if ('Notification' in window && Notification.permission === 'granted') {
      try {
        const timeMatch = String(n.message || '').match(/^\[([^\]]+)\]/);
        const titlePrefix = isPresentNotification(n)
          ? 'You are Present!'
          : timeMatch
          ? `Hostel ${timeMatch[1]}`
          : 'Hostel Alert';
        const osNotif = new Notification(`${titlePrefix} • ${n.recipient || role.toUpperCase()}`, {
          body: n.message,
          tag: `hostel-notif-${n.id}`,
          renotify: true,
          requireInteraction: true
        });
        osNotif.onclick = () => {
          window.focus();
          osNotif.close();
        };
      } catch {
        // ignore if OS blocks notification constructor
      }
    }
  }

  let isPollingNotifs = false;
  let pendingPollAgain = false;
  async function pollNewNotifications() {
    if (isPollingNotifs) {
      pendingPollAgain = true;
      return;
    }
    isPollingNotifs = true;
    try {
      const data = await apiGet(`/api/notifications?since_id=${lastPolledNotifId}`);
      if (!data || !data.ok) return;
      const incoming = (data.notifications || []).slice().reverse();
      const liveEv = data.live_present || null;
      const hasNewLive = Boolean(liveEv && liveEv.seq && liveEv.seq > lastLivePresentSeq);
      if (incoming.length === 0 && !hasNewLive) return;

      incoming.forEach((n, idx) => {
        if (n.id > lastPolledNotifId) lastPolledNotifId = n.id;
        if (idx === 0) {
          popOutNotification(n);
        } else {
          setTimeout(() => popOutNotification(n), idx * 120);
        }
      });
      if (hasNewLive) {
        lastLivePresentSeq = liveEv.seq;
        try {
          sessionStorage.setItem(`livePresentSeq_${username}`, String(lastLivePresentSeq));
        } catch {}
        popOutNotification(liveEv, true);
      }
      await Promise.all([loadSummary(), loadNotifications(), loadAttendance(), loadStudentFolders(), loadStudents(), loadMentors()]);
    } catch {
      // ignore transient poll hiccup
    } finally {
      isPollingNotifs = false;
      if (pendingPollAgain) {
        pendingPollAgain = false;
        pollNewNotifications();
      }
    }
  }

  function startNotificationPoller() {
    if (notifPollStarted) return;
    notifPollStarted = true;
    syncDesktopNotifButton();

    const maxId = cachedNotifications.reduce((m, n) => Math.max(m, n.id || 0), 0);
    lastPolledNotifId = maxId;

    if (cachedLivePresent && cachedLivePresent.seq) {
      let storedSeq = 0;
      try {
        storedSeq = Number(sessionStorage.getItem(`livePresentSeq_${username}`) || 0);
      } catch {}
      const tsMs = Date.parse(cachedLivePresent.timestamp || '');
      if (cachedLivePresent.seq > storedSeq && !Number.isNaN(tsMs) && Date.now() - tsMs <= 20000) {
        lastLivePresentSeq = cachedLivePresent.seq;
        try {
          sessionStorage.setItem(`livePresentSeq_${username}`, String(lastLivePresentSeq));
        } catch {}
        popOutNotification(cachedLivePresent, true);
      } else {
        lastLivePresentSeq = Math.max(storedSeq, cachedLivePresent.seq);
      }
    }

    // On Student/Mentor login or folder switch, pop any recent unread notification created within last 5 minutes
    if (role === 'student' || role === 'mentor') {
      const popped = getPoppedSet();
      const nowMs = Date.now();
      for (const n of cachedNotifications.slice(0, 5)) {
        if (n.delivery_status === 'Acknowledged' || popped.has(n.id)) continue;
        const tsMs = Date.parse(n.timestamp || '');
        if (!Number.isNaN(tsMs) && nowMs - tsMs <= 300000) {
          popOutNotification(n);
        }
      }
    }

    const triggerInstantSync = () => {
      pollNewNotifications();
      if (role === 'student') loadStudentFolders();
    };

    // Instant cross-tab sync within same browser (0ms wait)
    if (rtChannel) {
      rtChannel.onmessage = () => triggerInstantSync();
    }

    // Instant Server-Sent Events stream across any laptop/browser (<50ms latency)
    if (typeof EventSource !== 'undefined') {
      try {
        const tok = getTabToken();
        const streamUrl = tok ? `/api/notifications/stream?tab_token=${encodeURIComponent(tok)}` : '/api/notifications/stream';
        const es = new EventSource(streamUrl);
        es.onmessage = (ev) => {
          try {
            const payload = JSON.parse(ev.data || '{}');
            if (payload.event && payload.event !== 'connected') {
              triggerInstantSync();
            }
          } catch {
            triggerInstantSync();
          }
        };
      } catch {
        // Fallback polling continues cleanly below
      }
    }

    // Lightweight backup poller in case a proxy buffers SSE
    let timelineTick = 0;
    setInterval(() => {
      pollNewNotifications();
      timelineTick += 1;
      if (role === 'student') {
        loadStudentFolders();
      }
      const tlTab = document.getElementById('tab-timeline');
      if (role === 'admin' && timelineTick % 2 === 0 && tlTab && !tlTab.classList.contains('hidden')) {
        loadDemoTimeline();
      }
    }, 3000);
  }

  document.getElementById('desktopNotifBtn')?.addEventListener('click', async () => {
    if (!('Notification' in window)) return;
    const perm = await Notification.requestPermission();
    syncDesktopNotifButton();
    if (perm === 'granted') {
      playNotifChime();
      new Notification('Hostel Pop-Out Alerts Enabled', {
        body: 'Incoming hostel notifications will now pop out of the app onto your desktop.',
        tag: 'hostel-notif-enabled'
      });
    }
  });

  loadAll().then(startNotificationPoller);
})();
