/**
 * 3D VRM Character Avatar controller for J.A.R.V.I.S. HUD.
 * Lazy-loaded only when Avatar = "Character" is selected.
 * Uses local vendored three@0.170.0 and @pixiv/three-vrm@3.3.3 (no CDN).
 */
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { VRMLoaderPlugin, VRMUtils } from '@pixiv/three-vrm';

// Adjustable framing constants (model is in real-world meters, VRM 1.0 faces +Z)
const MODEL_URL = '/static/avatars/jarvis.vrm';
const CAMERA_FOV = 28;
const CAMERA_DISTANCE = 0.82;
const CAMERA_Y_OFFSET = 0.03;
const LOOK_AT_Y_OFFSET = -0.05;
const MAX_TEXTURE_SIZE = 1024;

// Base relaxed arm pose in VRM 1.0 normalized space (facing +Z, up +Y, left +X, right -X)
const BASE_POSE = {
  leftUpperArm:  { x: 0.06, y: 0.0,   z: -1.24 },
  rightUpperArm: { x: 0.06, y: 0.0,   z:  1.24 },
  leftLowerArm:  { x: 0.0,  y: -0.18, z: -0.12 },
  rightLowerArm: { x: 0.0,  y:  0.18, z:  0.12 },
};

const MOUTH_KEYS = ['aa', 'ih', 'ou', 'ee', 'oh'];

function capTexturesToMaxSize(root, maxSize = MAX_TEXTURE_SIZE) {
  const seen = new Set();
  let resizedCount = 0;
  let estSavedBytes = 0;
  root.traverse((obj) => {
    const mats = Array.isArray(obj.material) ? obj.material : obj.material ? [obj.material] : [];
    for (const mat of mats) {
      if (!mat) continue;
      for (const val of Object.values(mat)) {
        if (!val || typeof val !== 'object' || !val.isTexture || seen.has(val)) continue;
        seen.add(val);
        const img = val.image;
        if (!img) continue;
        const w = img.width || 0;
        const h = img.height || 0;
        if (w <= maxSize && h <= maxSize) continue;
        try {
          const scale = Math.min(maxSize / w, maxSize / h);
          const nw = Math.max(1, Math.round(w * scale));
          const nh = Math.max(1, Math.round(h * scale));
          const c = document.createElement('canvas');
          c.width = nw;
          c.height = nh;
          const ctx = c.getContext('2d');
          if (!ctx) continue;
          ctx.drawImage(img, 0, 0, nw, nh);
          val.image = c;
          val.needsUpdate = true;
          // RGBA8 uncompressed GPU estimate saved (including ~1.33x mipmap factor)
          estSavedBytes += Math.round((w * h - nw * nh) * 4 * 1.33);
          resizedCount++;
        } catch (_) {}
      }
    }
  });
  return { textureCount: seen.size, resizedCount, estSavedMB: +(estSavedBytes / (1024 * 1024)).toFixed(2) };
}

function readCssThemeColor() {
  const cs = getComputedStyle(document.body);
  const raw = (cs.getPropertyValue('--accent') || cs.getPropertyValue('--state-color') || '#f59e0b').trim();
  try {
    return new THREE.Color(raw);
  } catch (_) {
    return new THREE.Color(0xf59e0b);
  }
}

function readCssStateColor() {
  const cs = getComputedStyle(document.body);
  const raw = (cs.getPropertyValue('--state-color') || cs.getPropertyValue('--accent') || '#22c7ff').trim();
  try {
    return new THREE.Color(raw);
  } catch (_) {
    return new THREE.Color(0x22c7ff);
  }
}

function disposeObject3D(root) {
  if (!root) return;
  const disposedMats = new Set();
  const disposedTex = new Set();
  root.traverse((obj) => {
    if (obj.geometry && typeof obj.geometry.dispose === 'function') {
      obj.geometry.dispose();
    }
    const mats = Array.isArray(obj.material) ? obj.material : obj.material ? [obj.material] : [];
    for (const mat of mats) {
      if (!mat || disposedMats.has(mat)) continue;
      disposedMats.add(mat);
      for (const val of Object.values(mat)) {
        if (val && typeof val === 'object' && val.isTexture && !disposedTex.has(val)) {
          disposedTex.add(val);
          if (typeof val.dispose === 'function') val.dispose();
        }
      }
      if (typeof mat.dispose === 'function') mat.dispose();
    }
  });
}

function lerp(a, b, t) {
  return a + (b - a) * t;
}

export async function mountAvatar(container, opts = {}) {
  const width = Math.max(200, container.clientWidth || 340);
  const height = Math.max(240, container.clientHeight || 380);

  let effectsMode = (opts.effects || 'high').toLowerCase();
  let state = String(opts.state || 'idle').toLowerCase();
  if (state === 'executing') state = 'acting';

  // Renderer
  const renderer = new THREE.WebGLRenderer({
    alpha: true,
    antialias: effectsMode !== 'low',
    powerPreference: 'default',
  });
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.05;
  renderer.setClearColor(0x000000, 0);

  const computePixelRatio = () => {
    if (effectsMode === 'low' || effectsMode === 'off') return 1;
    return Math.min(window.devicePixelRatio || 1, 2);
  };
  renderer.setPixelRatio(computePixelRatio());
  renderer.setSize(width, height, false);
  renderer.domElement.style.width = '100%';
  renderer.domElement.style.height = '100%';
  renderer.domElement.style.display = 'block';
  renderer.domElement.setAttribute('aria-label', 'J.A.R.V.I.S. 3D Character Avatar');

  container.innerHTML = '';
  container.appendChild(renderer.domElement);

  // Scene & camera
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(CAMERA_FOV, width / height, 0.05, 20);

  // Lighting (soft key + hemisphere + theme-colored rim)
  const hemiLight = new THREE.HemisphereLight(0xdbeafe, 0x1e293b, 0.95);
  scene.add(hemiLight);

  const keyLight = new THREE.DirectionalLight(0xffffff, 1.35);
  keyLight.position.set(1.2, 1.8, 2.2);
  scene.add(keyLight);

  const rimColor = readCssThemeColor();
  const rimLight = new THREE.DirectionalLight(rimColor, 1.15);
  rimLight.position.set(-1.6, 1.5, -1.8);
  scene.add(rimLight);

  const fillLight = new THREE.DirectionalLight(readCssStateColor(), 0.45);
  fillLight.position.set(-1.4, 0.8, 1.6);
  scene.add(fillLight);

  // Optional lookAt target object
  const lookAtTarget = new THREE.Object3D();
  lookAtTarget.position.set(0, 1.45, 2.0);
  scene.add(lookAtTarget);

  // Load VRM using three-vrm v2+/v3+ API
  const loader = new GLTFLoader();
  loader.register((parser) => new VRMLoaderPlugin(parser));
  const gltf = await loader.loadAsync(MODEL_URL);
  const vrm = gltf.userData.vrm;
  if (!vrm) {
    disposeObject3D(gltf.scene);
    renderer.dispose();
    renderer.forceContextLoss();
    throw new Error('Loaded GLTF does not contain userData.vrm');
  }

  // Only rotate VRM 0.x models (jarvis.vrm is VRM 1.0)
  const metaVersion = String(vrm.meta?.metaVersion || '');
  if (metaVersion === '0') {
    VRMUtils.rotateVRM0(vrm);
  }
  if (typeof VRMUtils.removeUnnecessaryVertices === 'function') {
    try { VRMUtils.removeUnnecessaryVertices(gltf.scene); } catch (_) {}
  }
  if (typeof VRMUtils.combineSkeletons === 'function') {
    try { VRMUtils.combineSkeletons(gltf.scene); } catch (_) {}
  }
  if (typeof VRMUtils.removeUnnecessaryJoints === 'function') {
    try { VRMUtils.removeUnnecessaryJoints(gltf.scene); } catch (_) {}
  }

  // Cap oversized textures to 1024px to reduce GPU/RAM footprint
  const texStats = capTexturesToMaxSize(vrm.scene, MAX_TEXTURE_SIZE);
  // Release GLTF JSON/parser references we no longer need
  try {
    if (gltf.parser) {
      gltf.parser.json = null;
      gltf.parser.cache?.removeAll?.();
    }
  } catch (_) {}

  // Keep real-world meters (do NOT scale down)
  scene.add(vrm.scene);

  // Enable frustumCulled = false on skinned meshes to avoid popping during head/neck motion
  vrm.scene.traverse((obj) => {
    if (obj.isMesh) obj.frustumCulled = false;
  });

  // Attach lookAt target if supported
  if (vrm.lookAt) {
    vrm.lookAt.target = lookAtTarget;
  }

  // Cache normalized bones
  const getBone = (name) => {
    try {
      return vrm.humanoid?.getNormalizedBoneNode(name) || null;
    } catch (_) {
      return null;
    }
  };
  const headBone = getBone('head');
  const neckBone = getBone('neck');
  const chestBone = getBone('chest') || getBone('upperChest');
  const spineBone = getBone('spine');
  const leftShoulder = getBone('leftShoulder');
  const rightShoulder = getBone('rightShoulder');
  const leftUpperArm = getBone('leftUpperArm');
  const rightUpperArm = getBone('rightUpperArm');
  const leftLowerArm = getBone('leftLowerArm');
  const rightLowerArm = getBone('rightLowerArm');

  // Apply base relaxed arm pose helper (called every frame so arms never revert to T-pose)
  function applyBaseArmPose(breathOffset) {
    if (leftUpperArm) {
      leftUpperArm.rotation.set(
        BASE_POSE.leftUpperArm.x,
        BASE_POSE.leftUpperArm.y,
        BASE_POSE.leftUpperArm.z - breathOffset * 0.6,
      );
    }
    if (rightUpperArm) {
      rightUpperArm.rotation.set(
        BASE_POSE.rightUpperArm.x,
        BASE_POSE.rightUpperArm.y,
        BASE_POSE.rightUpperArm.z + breathOffset * 0.6,
      );
    }
    if (leftLowerArm) {
      leftLowerArm.rotation.set(
        BASE_POSE.leftLowerArm.x,
        BASE_POSE.leftLowerArm.y,
        BASE_POSE.leftLowerArm.z,
      );
    }
    if (rightLowerArm) {
      rightLowerArm.rotation.set(
        BASE_POSE.rightLowerArm.x,
        BASE_POSE.rightLowerArm.y,
        BASE_POSE.rightLowerArm.z,
      );
    }
  }
  applyBaseArmPose(0);

  // Frame camera using head bone world position (VRM 1.0 faces +Z)
  vrm.scene.updateMatrixWorld(true);
  const headWorld = new THREE.Vector3();
  if (headBone) {
    headBone.getWorldPosition(headWorld);
  } else {
    const box = new THREE.Box3().setFromObject(vrm.scene);
    const size = new THREE.Vector3();
    box.getSize(size);
    headWorld.set(0, box.max.y - size.y * 0.1, 0);
  }

  camera.position.set(headWorld.x, headWorld.y + CAMERA_Y_OFFSET, headWorld.z + CAMERA_DISTANCE);
  const lookPoint = new THREE.Vector3(headWorld.x, headWorld.y + LOOK_AT_Y_OFFSET, headWorld.z);
  camera.lookAt(lookPoint);
  lookAtTarget.position.set(headWorld.x, headWorld.y, headWorld.z + 2.0);

  // ResizeObserver strictly on the container
  const ro = new ResizeObserver(() => {
    if (!running || disposed) return;
    const w = Math.max(120, container.clientWidth || 340);
    const h = Math.max(180, container.clientHeight || 380);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setPixelRatio(computePixelRatio());
    renderer.setSize(w, h, false);
  });
  ro.observe(container);

  // Animation & expression state
  const clock = new THREE.Clock();
  let running = true;
  let disposed = false;
  let rafId = null;
  let lastDrawMs = 0;
  let elapsed = 0;
  let frameCount = 0;
  let lastRenderMs = 0;

  // Audio / lip sync
  let rawLevel = 0;
  let smoothLevel = 0;
  let mouthActive = false;

  // Blinking
  let nextBlinkAt = 2.0 + Math.random() * 3.5;
  let blinkElapsed = -1;
  const blinkDuration = 0.15;

  // Smoothed expression & pose weights
  const exprWeights = {
    aa: 0, ih: 0, ou: 0, ee: 0, oh: 0,
    blink: 0, happy: 0, sad: 0, angry: 0, relaxed: 0, surprised: 0,
  };
  const targetLook = new THREE.Vector3(headWorld.x, headWorld.y, headWorld.z + 2.0);
  const curLook = targetLook.clone();
  const pose = {
    headX: 0, headY: 0, headZ: 0,
    neckZ: 0,
    chestX: 0,
  };
  const targetRim = rimColor.clone();
  const targetFill = readCssStateColor();

  function setExpr(key, val) {
    try {
      vrm.expressionManager?.setValue(key, Math.max(0, Math.min(1, val)));
    } catch (_) {}
  }

  function resetMouth() {
    for (const k of MOUTH_KEYS) {
      exprWeights[k] = 0;
      setExpr(k, 0);
    }
    mouthActive = false;
  }

  function updateThemeColor() {
    targetRim.copy(readCssThemeColor());
    targetFill.copy(readCssStateColor());
  }

  function renderFrame(delta) {
    elapsed += delta;

    // Smooth rim/fill lights toward active CSS theme/state color (skip once converged)
    const rimDist = Math.abs(rimLight.color.r - targetRim.r) + Math.abs(rimLight.color.g - targetRim.g) + Math.abs(rimLight.color.b - targetRim.b);
    if (rimDist > 0.003) rimLight.color.lerp(targetRim, Math.min(1, delta * 4));
    const fillDist = Math.abs(fillLight.color.r - targetFill.r) + Math.abs(fillLight.color.g - targetFill.g) + Math.abs(fillLight.color.b - targetFill.b);
    if (fillDist > 0.003) fillLight.color.lerp(targetFill, Math.min(1, delta * 4));

    // Random blink (every 2-6s, ~150ms)
    let blinkTarget = 0;
    if (state === 'killed') {
      blinkTarget = 0.85;
    } else if (elapsed >= nextBlinkAt) {
      blinkElapsed = 0;
      nextBlinkAt = elapsed + 2.0 + Math.random() * 4.0;
    }
    if (blinkElapsed >= 0 && state !== 'killed') {
      blinkElapsed += delta;
      const p = blinkElapsed / blinkDuration;
      if (p >= 1) {
        blinkElapsed = -1;
        blinkTarget = 0;
      } else {
        blinkTarget = Math.sin(p * Math.PI);
      }
    }

    // Target expression & pose by WebSocket state
    let tSurprised = 0;
    let tRelaxed = 0;
    let tSad = 0;
    let tHeadX = 0;
    let tHeadY = 0;
    let tHeadZ = 0;
    let tNeckZ = 0;
    let tChestX = 0;

    // Slow breathing (chest/spine/shoulders)
    const breathAmp = state === 'killed' ? 0.0 : state === 'speaking' ? 0.022 : 0.015;
    const breath = Math.sin(elapsed * 1.4) * breathAmp;
    tChestX = breath;

    if (state === 'idle') {
      tHeadY = Math.sin(elapsed * 0.45) * 0.05;
      tHeadX = Math.sin(elapsed * 0.35) * 0.025;
      tHeadZ = Math.sin(elapsed * 0.3) * 0.02;
      targetLook.set(headWorld.x + Math.sin(elapsed * 0.4) * 0.2, headWorld.y, headWorld.z + 2.0);
    } else if (state === 'listening') {
      tHeadZ = 0.075;
      tNeckZ = 0.03;
      tHeadX = -0.03;
      tSurprised = 0.16;
      tRelaxed = 0.2;
      targetLook.set(headWorld.x, headWorld.y + 0.02, headWorld.z + 2.0);
    } else if (state === 'thinking') {
      tHeadZ = -0.065;
      tHeadY = -0.1;
      tHeadX = -0.055;
      tRelaxed = 0.1;
      targetLook.set(headWorld.x + 0.65, headWorld.y + 0.48, headWorld.z + 2.0);
    } else if (state === 'speaking') {
      // Small nods + subtle sway synced with speech
      tHeadX = Math.sin(elapsed * 3.1) * 0.035 + smoothLevel * 0.06;
      tHeadY = Math.sin(elapsed * 1.3) * 0.04;
      tHeadZ = Math.sin(elapsed * 0.9) * 0.025;
      targetLook.set(headWorld.x, headWorld.y, headWorld.z + 2.0);
    } else if (state === 'acting') {
      tHeadX = 0.04;
      tHeadY = Math.sin(elapsed * 0.8) * 0.06;
      targetLook.set(headWorld.x, headWorld.y - 0.18, headWorld.z + 2.0);
    } else if (state === 'error') {
      tSad = 0.35;
      tSurprised = 0.2;
      tHeadZ = -0.05;
      tHeadX = 0.04;
      targetLook.set(headWorld.x, headWorld.y - 0.1, headWorld.z + 2.0);
    } else if (state === 'killed') {
      tHeadX = 0.08;
      tChestX = 0;
      targetLook.set(headWorld.x, headWorld.y - 0.4, headWorld.z + 2.0);
    }

    // Audio lip-sync smoothing (fast attack 0.5, slow release 0.15)
    const atkRel = rawLevel > smoothLevel ? 0.5 : 0.15;
    smoothLevel = lerp(smoothLevel, state === 'speaking' ? rawLevel : 0, atkRel);

    const tMouth = { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0 };
    if (state === 'speaking' && smoothLevel > 0.02) {
      mouthActive = true;
      tMouth.aa = Math.min(0.7, smoothLevel * 0.78);
      // Cycle secondary vowels slowly at low weights (0.1–0.3) to avoid flapping
      const ph = elapsed * 2.2;
      tMouth.oh = Math.min(0.3, (0.5 + 0.5 * Math.sin(ph)) * 0.24 * smoothLevel);
      tMouth.ou = Math.min(0.28, (0.5 + 0.5 * Math.sin(ph + 2.1)) * 0.2 * smoothLevel);
      tMouth.ee = Math.min(0.25, (0.5 + 0.5 * Math.sin(ph + 4.2)) * 0.18 * smoothLevel);
    } else if (mouthActive && smoothLevel <= 0.02) {
      resetMouth();
    }

    // Blend expression weights smoothly
    const eBlend = Math.min(1, delta * 10);
    exprWeights.blink = state === 'killed' ? lerp(exprWeights.blink, blinkTarget, delta * 5) : blinkTarget;
    exprWeights.surprised = lerp(exprWeights.surprised, tSurprised, eBlend);
    exprWeights.relaxed = lerp(exprWeights.relaxed, tRelaxed, eBlend);
    exprWeights.sad = lerp(exprWeights.sad, tSad, eBlend);
    for (const k of MOUTH_KEYS) {
      if (!mouthActive && exprWeights[k] === 0 && tMouth[k] === 0) continue;
      exprWeights[k] = lerp(exprWeights[k], tMouth[k], state === 'speaking' ? 0.45 : 0.25);
      setExpr(k, exprWeights[k]);
    }
    setExpr('blink', exprWeights.blink);
    setExpr('surprised', exprWeights.surprised);
    setExpr('relaxed', exprWeights.relaxed);
    setExpr('sad', exprWeights.sad);

    // Blend bone poses smoothly
    const pBlend = Math.min(1, delta * 6);
    pose.headX = lerp(pose.headX, tHeadX, pBlend);
    pose.headY = lerp(pose.headY, tHeadY, pBlend);
    pose.headZ = lerp(pose.headZ, tHeadZ, pBlend);
    pose.neckZ = lerp(pose.neckZ, tNeckZ, pBlend);
    pose.chestX = lerp(pose.chestX, tChestX, pBlend);

    // Always apply base relaxed arm pose every frame as foundation for all states
    applyBaseArmPose(breath);

    if (headBone) {
      headBone.rotation.set(pose.headX, pose.headY, pose.headZ);
    }
    if (neckBone) {
      neckBone.rotation.z = pose.neckZ;
    }
    if (chestBone) {
      chestBone.rotation.x = pose.chestX;
    }
    if (spineBone) {
      spineBone.rotation.x = pose.chestX * 0.4;
    }
    if (leftShoulder) {
      leftShoulder.rotation.z = -Math.max(0, breath) * 0.7;
    }
    if (rightShoulder) {
      rightShoulder.rotation.z = Math.max(0, breath) * 0.7;
    }

    // Update lookAt target
    curLook.lerp(targetLook, Math.min(1, delta * 5));
    lookAtTarget.position.copy(curLook);

    // Advance VRM spring bones & expressions
    vrm.update(delta);
    renderer.render(scene, camera);
  }

  function currentFpsInterval() {
    if (effectsMode === 'low') return 33; // ~30fps on Low
    if (state === 'idle' || state === 'killed') return 33; // ~30fps when idle/killed
    return 0; // full frame rate for speaking/listening/thinking/acting
  }

  function tick(now) {
    if (!running || disposed || document.hidden) {
      rafId = null;
      return;
    }
    const minInterval = currentFpsInterval();
    if (minInterval > 0 && now - lastDrawMs < minInterval) {
      rafId = requestAnimationFrame(tick);
      return;
    }
    lastDrawMs = now;
    const t0 = performance.now();
    const delta = Math.min(0.05, clock.getDelta());
    renderFrame(delta);
    lastRenderMs = +(performance.now() - t0).toFixed(2);
    frameCount++;
    rafId = requestAnimationFrame(tick);
  }

  function onVisibilityChange() {
    if (disposed) return;
    if (document.hidden) {
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
    } else if (running && rafId === null) {
      clock.getDelta(); // avoid huge delta spike after tab hidden
      rafId = requestAnimationFrame(tick);
    }
  }
  document.addEventListener('visibilitychange', onVisibilityChange);

  // Initial render + start loop
  clock.getDelta();
  renderFrame(0.016);
  if (!document.hidden && effectsMode !== 'off') {
    rafId = requestAnimationFrame(tick);
  }

  return {
    setState(nextState) {
      const s = String(nextState || 'idle').toLowerCase();
      const mapped = s === 'executing' ? 'acting' : s;
      if (state === 'speaking' && mapped !== 'speaking') {
        rawLevel = 0;
        smoothLevel = 0;
        resetMouth();
      }
      state = mapped;
      updateThemeColor();
      if (effectsMode === 'off' && !disposed) renderFrame(0.016);
    },
    setLevel(v) {
      rawLevel = Math.max(0, Math.min(1, Number(v) || 0));
    },
    setEffects(mode) {
      effectsMode = String(mode || 'high').toLowerCase();
      renderer.setPixelRatio(computePixelRatio());
      const w = Math.max(120, container.clientWidth || 340);
      const h = Math.max(180, container.clientHeight || 380);
      renderer.setSize(w, h, false);
      if (effectsMode === 'off') {
        if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
        renderFrame(0.016);
      } else if (running && !document.hidden && rafId === null) {
        clock.getDelta();
        rafId = requestAnimationFrame(tick);
      }
    },
    updateThemeColor() {
      updateThemeColor();
      if (effectsMode === 'off' && !disposed) renderFrame(0.016);
    },
    debugInfo() {
      const minInterval = currentFpsInterval();
      return {
        state,
        metaVersion,
        headWorld: headWorld.toArray(),
        texStats,
        aa: exprWeights.aa,
        oh: exprWeights.oh,
        smoothLevel,
        frameCount,
        lastRenderMs,
        fpsCap: effectsMode === 'off' ? 0 : (minInterval > 0 ? Math.round(1000 / minInterval) : 60),
        running,
        disposed,
      };
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      running = false;
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
      document.removeEventListener('visibilitychange', onVisibilityChange);
      ro.disconnect();
      disposeObject3D(vrm.scene);
      scene.clear();
      try {
        renderer.dispose();
        renderer.forceContextLoss();
      } catch (_) {}
      if (renderer.domElement.parentNode === container) {
        container.removeChild(renderer.domElement);
      }
    },
  };
}
