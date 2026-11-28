(() => {
  // iOS hardware volume is separate from HTML media mute. Unmute directly
  // within an explicit tap so Safari can authorize playback with audio.
  function initializeTouchVideoSound(video, playOnRequest = null) {
    const host = video.parentElement;
    if (!host || host.querySelector('.touch-video-sound')) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'touch-video-sound';
    const sync = () => {
      const silent = video.muted || video.volume === 0;
      const needsPlay = playOnRequest && (video.paused || video.ended);
      button.textContent = needsPlay ? 'Play' : silent ? 'Sound on' : 'Mute';
      button.setAttribute('aria-label', needsPlay ? 'Play video' : silent ? 'Turn video sound on' : 'Mute video');
    };
    button.addEventListener('keydown', (event) => event.stopPropagation());
    button.addEventListener('click', (event) => {
      event.stopPropagation();
      if (playOnRequest && (video.paused || video.ended)) {
        void playOnRequest();
        return;
      }
      const silent = video.muted || video.volume === 0;
      if (silent && video.volume === 0) video.volume = 1;
      video.muted = !silent;
      if (silent) video.play().catch(() => {});
      sync();
    });
    ['volumechange', 'play', 'pause', 'ended'].forEach(event => video.addEventListener(event, sync));
    host.append(button);
    sync();
  }
  window.initializeTouchVideoSound = initializeTouchVideoSound;

  function initializeInlineReelTrack(options) {
    const {
      trackId,
      statusNodeId = null,
      defaultStatus = "Tap any reel for sound",
      enableArrowNav = false,
      pendingTemplateId = null,
      activeStatusText = null,
      pauseWhenOutOfView = false,
    } = options || {};

    const track =
      typeof trackId === "string" ? document.getElementById(trackId) : null;
    if (!track) {
      return;
    }

    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const manualPlayback = reducedMotion || Boolean(navigator.connection?.saveData);
    track.classList.toggle("is-manual-playback", manualPlayback);

    const pending = pendingTemplateId && document.getElementById(pendingTemplateId);
    const cards = Array.from(track.querySelectorAll(".inline-reel-card"));
    const videos = Array.from(track.querySelectorAll(".inline-reel-video"));
    const statusNode = statusNodeId
      ? document.getElementById(statusNodeId)
      : null;
    const TOUCH_CONTROLS_HIDE_DELAY_MS = 2400;
    let activeCard = null;
    let preferredMutedState = true;
    let preferredVolumeLevel = 1;
    let scrollCueFrame = 0;
    let trackInViewport = true;
    let viewportPausedPlayback = false;
    let searchFocusPausedPlayback = false;
    let keepFullscreenOnAdvance = false;
    let fullscreenHostCard = null;
    let fullscreenPlaybackIndex = -1;
    let alignmentSettleTimers = [];
    let controlsHideTimer = 0;
    const searchInputSelector = 'input[type="search"], .nav-search-input';
    const supportsHover =
      window.matchMedia &&
      window.matchMedia("(hover: hover) and (pointer: fine)").matches;

    function pauseActiveCardPlayback() {
      if (!activeCard) {
        return;
      }

      const video = activeCard.querySelector(".inline-reel-video");
      if (!video) {
        return;
      }

      video.pause();
    }

    function pauseActiveCardPlaybackForViewport() {
      if (!activeCard) {
        return;
      }

      const video = activeCard.querySelector(".inline-reel-video");
      if (!video || video.paused || video.ended) {
        return;
      }

      viewportPausedPlayback = true;
      video.pause();
    }

    function isSearchInputTarget(target) {
      return Boolean(
        target instanceof Element && target.matches(searchInputSelector),
      );
    }

    function isSearchInputFocused() {
      return isSearchInputTarget(document.activeElement);
    }

    function pauseActiveCardPlaybackForSearchFocus() {
      if (!activeCard) {
        return;
      }

      const video = activeCard.querySelector(".inline-reel-video");
      if (!video) {
        return;
      }

      searchFocusPausedPlayback = true;
      video.pause();
    }

    function resumeDeferredPlayback() {
      if (manualPlayback) return;
      if (
        (!viewportPausedPlayback && !searchFocusPausedPlayback) ||
        !activeCard
      ) {
        return;
      }

      if (pauseWhenOutOfView && !trackInViewport) {
        return;
      }

      if (isSearchInputFocused()) {
        return;
      }

      const video = activeCard.querySelector(".inline-reel-video");
      if (!video || video.ended || isVideoPresentingFullscreen(video)) {
        return;
      }

      viewportPausedPlayback = false;
      searchFocusPausedPlayback = false;
      loadVideo(video);
      const playPromise = video.play();
      if (playPromise && typeof playPromise.catch === "function") {
        playPromise.catch(() => {
          if (isSearchInputFocused()) {
            searchFocusPausedPlayback = true;
            return;
          }

          if (pauseWhenOutOfView && !trackInViewport) {
            viewportPausedPlayback = true;
          }
        });
      }
    }

    function resumeViewportPausedPlayback() {
      resumeDeferredPlayback();
    }

    function rememberPreferredPlaybackState(video) {
      if (!video) {
        return;
      }

      preferredMutedState = video.muted;
      preferredVolumeLevel = Math.min(1, Math.max(0, video.volume));
    }

    function clearControlsHideTimer() {
      if (!controlsHideTimer) {
        return;
      }

      window.clearTimeout(controlsHideTimer);
      controlsHideTimer = 0;
    }

    function clearAlignmentSettleTimers() {
      alignmentSettleTimers.forEach((timer) => {
        window.clearTimeout(timer);
      });
      alignmentSettleTimers = [];
    }

    function setControlsVisibility(video, visible) {
      if (!video) {
        return;
      }

      if (visible || isVideoPresentingFullscreen(video)) {
        clearControlsHideTimer();
        video.controls = true;
        return;
      }

      if (
        video !== (activeCard && activeCard.querySelector(".inline-reel-video"))
      ) {
        video.controls = false;
        return;
      }

      video.controls = false;
    }

    function scheduleControlsHide(video, delay = TOUCH_CONTROLS_HIDE_DELAY_MS) {
      if (!video || isVideoPresentingFullscreen(video)) {
        return;
      }

      clearControlsHideTimer();
      controlsHideTimer = window.setTimeout(() => {
        controlsHideTimer = 0;
        setControlsVisibility(video, false);
      }, delay);
    }

    function revealControlsForCard(card, options = {}) {
      const { autoHide = !supportsHover } = options;
      if (!card || card !== activeCard) {
        return;
      }

      const video = card.querySelector(".inline-reel-video");
      if (!video) {
        return;
      }

      setControlsVisibility(video, true);
      if (autoHide) {
        scheduleControlsHide(video);
      }
    }

    function isNearPlaybackEnd(video) {
      if (!video || !Number.isFinite(video.duration) || video.duration <= 0) {
        return false;
      }

      return video.currentTime >= Math.max(0, video.duration - 0.25);
    }

    function isVideoPresentingFullscreen(video) {
      if (!video) {
        return false;
      }

      return Boolean(
        document.fullscreenElement === video ||
        document.webkitFullscreenElement === video ||
        video.webkitDisplayingFullscreen,
      );
    }

    function resetFullscreenPlaybackSession() {
      fullscreenHostCard = null;
      fullscreenPlaybackIndex = -1;
    }

    function getFullscreenSequenceCard() {
      if (fullscreenPlaybackIndex < 0) {
        return null;
      }

      return cards[fullscreenPlaybackIndex] || null;
    }

    function getPlaybackIndexForCard(card) {
      if (card && fullscreenHostCard === card && fullscreenPlaybackIndex >= 0) {
        return fullscreenPlaybackIndex;
      }

      return cards.indexOf(card);
    }

    async function syncInlineCardFromFullscreenExit() {
      const sequenceCard = getFullscreenSequenceCard();
      resetFullscreenPlaybackSession();
      if (!sequenceCard || sequenceCard === activeCard) {
        return;
      }

      await activateCard(sequenceCard, {
        scrollIntoView: true,
        scrollAlignment: "start",
      });
    }

    async function enterVideoFullscreen(video) {
      if (!video || isVideoPresentingFullscreen(video)) {
        return;
      }

      if (typeof video.requestFullscreen === "function") {
        try {
          await video.requestFullscreen();
          return;
        } catch (_err) {
          // Fall back to vendor-prefixed fullscreen when available.
        }
      }

      if (typeof video.webkitEnterFullscreen === "function") {
        try {
          video.webkitEnterFullscreen();
        } catch (_err) {
          // Ignore unsupported fullscreen transitions.
        }
      }
    }

    function alignCardToTrackStart(card, behavior = "smooth") {
      if (!card || typeof track.scrollTo !== "function") {
        return;
      }

      const trackRect = track.getBoundingClientRect();
      const cardRect = card.getBoundingClientRect();
      const trackStyles = window.getComputedStyle(track);
      const trackPaddingStart = Number.parseFloat(trackStyles.paddingLeft) || 0;
      const maxScrollLeft = Math.max(0, track.scrollWidth - track.clientWidth);
      const targetLeft =
        track.scrollLeft + cardRect.left - trackRect.left - trackPaddingStart;

      track.scrollTo({
        left: Math.min(maxScrollLeft, Math.max(0, targetLeft)),
        behavior,
      });
    }

    function settleCardAtTrackStart(card, behavior = "smooth") {
      if (!card) {
        return;
      }

      clearAlignmentSettleTimers();
      alignCardToTrackStart(card, behavior);

      [120, 240].forEach((delay) => {
        const timer = window.setTimeout(() => {
          alignCardToTrackStart(card, "auto");
          alignmentSettleTimers = alignmentSettleTimers.filter(
            (activeTimer) => activeTimer !== timer,
          );
        }, delay);
        alignmentSettleTimers.push(timer);
      });
    }

    function scrollCardIntoView(card, options = {}) {
      const { alignment = "center", behavior = reducedMotion ? "auto" : "smooth" } = options;
      if (!card) {
        return;
      }

      if (alignment === "start") {
        settleCardAtTrackStart(card, behavior);
        return;
      }

      card.scrollIntoView({
        behavior,
        block: "nearest",
        inline: "center",
      });
    }

    function setupViewportPauseGuard() {
      if (!pauseWhenOutOfView || typeof IntersectionObserver !== "function") {
        return;
      }

      const viewportObserver = new IntersectionObserver(
        (entries) => {
          const [entry] = entries;
          const isVisible = Boolean(
            entry && entry.isIntersecting && entry.intersectionRatio >= 0.2,
          );
          trackInViewport = isVisible;

          if (!isVisible) {
            pauseActiveCardPlaybackForViewport();
            return;
          }

          resumeViewportPausedPlayback();
        },
        {
          root: null,
          threshold: [0, 0.2, 0.4],
        },
      );

      viewportObserver.observe(track);
    }

    function queueScrollCueRefresh() {
      if (typeof window.refreshScrollCue !== "function" || scrollCueFrame) {
        return;
      }

      scrollCueFrame = window.requestAnimationFrame(() => {
        scrollCueFrame = 0;
        window.refreshScrollCue(track);
      });
    }

    function setTrackStatus(text) {
      if (statusNode) {
        statusNode.textContent = text;
      }
    }

    function getVisibleCardMetrics(card) {
      if (!card) {
        return null;
      }

      const trackRect = track.getBoundingClientRect();
      const cardRect = card.getBoundingClientRect();
      const visibleWidth =
        Math.min(trackRect.right, cardRect.right) -
        Math.max(trackRect.left, cardRect.left);
      if (visibleWidth <= 0) {
        return null;
      }

      const cardWidth = Math.max(cardRect.width, 1);
      const trackCenter = trackRect.left + trackRect.width / 2;
      const cardCenter = cardRect.left + cardRect.width / 2;

      return {
        card,
        index: cards.indexOf(card),
        visibleRatio: visibleWidth / cardWidth,
        centerOffset: Math.abs(cardCenter - trackCenter),
      };
    }

    function getScrollCueTargetCard(direction) {
      const visibleCards = cards
        .map((card) => getVisibleCardMetrics(card))
        .filter((metric) => metric && metric.visibleRatio >= 0.2);
      if (!visibleCards.length) {
        return null;
      }

      const activeIndex = activeCard ? cards.indexOf(activeCard) : -1;
      const directionalCards = visibleCards.filter(({ index }) => {
        if (activeIndex < 0) {
          return true;
        }

        return direction === "left" ? index < activeIndex : index > activeIndex;
      });
      const preferredCards = directionalCards.length
        ? directionalCards
        : visibleCards;

      preferredCards.sort((leftMetric, rightMetric) => {
        if (directionalCards.length) {
          return direction === "left"
            ? rightMetric.index - leftMetric.index
            : leftMetric.index - rightMetric.index;
        }

        if (leftMetric.centerOffset !== rightMetric.centerOffset) {
          return leftMetric.centerOffset - rightMetric.centerOffset;
        }

        return direction === "left"
          ? rightMetric.index - leftMetric.index
          : leftMetric.index - rightMetric.index;
      });

      return preferredCards[0] ? preferredCards[0].card : null;
    }

    function loadVideo(video) {
      if (!video) {
        return;
      }

      if (video.dataset.loadedSrc === "true") {
        return;
      }

      const src = video.getAttribute("data-src");
      if (!src) {
        return;
      }

      if (video.getAttribute("src") === src) {
        video.dataset.loadedSrc = "true";
        return;
      }

      video.src = src;
      video.dataset.loadedSrc = "true";
      video.load();
    }

    function primeThumbnailFrame(video, card, eager = false) {
      if (!video || !card || video.dataset.thumbnailPrimed === "true") {
        return;
      }

      const markLoaded = () => {
        card.classList.add("is-loaded");
        video.dataset.thumbnailPrimed = "true";
      };

      const seekToFrame = () => {
        if (video.dataset.thumbnailPrimed === "true") {
          return;
        }

        if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
          markLoaded();
          return;
        }

        const handleSeeked = () => {
          video.removeEventListener("seeked", handleSeeked);
          markLoaded();
        };

        video.addEventListener("seeked", handleSeeked, { once: true });
        try {
          video.currentTime = Math.min(
            0.08,
            Number.isFinite(video.duration) ? video.duration || 0.08 : 0.08,
          );
        } catch (_err) {
          markLoaded();
        }
      };

      if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
        markLoaded();
        return;
      }

      video.addEventListener("loadeddata", markLoaded, { once: true });
      video.addEventListener("loadedmetadata", seekToFrame, { once: true });
      if (eager) {
        loadVideo(video);
      }
    }

    function syncCardState(card, active) {
      card.classList.toggle("is-active", active);
      card.setAttribute("aria-expanded", active ? "true" : "false");
      queueScrollCueRefresh();
    }

    function muteAndPauseOtherReels(exceptCard = null) {
      cards.forEach((card) => {
        const video = card.querySelector(".inline-reel-video");
        if (!video || card === exceptCard) {
          return;
        }

        video.muted = true;
        setControlsVisibility(video, false);
        video.pause();
        if (card.classList.contains("is-active")) {
          syncCardState(card, false);
        }
      });
    }

    function playMuted(video, enableControls = false) {
      loadVideo(video);
      setControlsVisibility(video, enableControls);
      video.volume = preferredVolumeLevel;
      video.muted = true;
      preferredMutedState = true;
      const playPromise = video.play();
      if (playPromise && typeof playPromise.catch === "function") {
        playPromise.catch(() => {
          // Autoplay may be deferred by browser policy.
        });
      }
    }

    async function continueFullscreenPlayback(
      currentCard,
      currentVideo,
      nextCard,
    ) {
      if (!currentCard || !currentVideo || !nextCard) {
        return false;
      }

      const nextVideo = nextCard.querySelector(".inline-reel-video");
      const nextSrc = nextVideo
        ? nextVideo.getAttribute("data-src") || nextVideo.getAttribute("src")
        : null;
      if (!nextSrc) {
        return false;
      }

      fullscreenHostCard = currentCard;
      fullscreenPlaybackIndex = cards.indexOf(nextCard);
      if (fullscreenPlaybackIndex < 0) {
        resetFullscreenPlaybackSession();
        return false;
      }

      loadVideo(nextVideo);
      if (activeCard && activeCard !== nextCard) {
        syncCardState(activeCard, false);
      }
      syncCardState(nextCard, true);
      scrollCardIntoView(nextCard, { alignment: "start" });

      currentVideo.controls = true;
      currentVideo.volume = preferredVolumeLevel;
      currentVideo.muted = preferredMutedState;

      if (currentVideo.getAttribute("src") !== nextSrc) {
        currentVideo.src = nextSrc;
      }
      currentVideo.load();

      try {
        await currentVideo.play();
      } catch (_err) {
        if (!preferredMutedState) {
          currentVideo.muted = true;
        }

        try {
          await currentVideo.play();
        } catch (_playErr) {
          return false;
        }
      }

      return true;
    }

    async function transferWebkitFullscreenPlayback(currentVideo, nextCard) {
      if (!currentVideo || !nextCard) {
        return false;
      }

      const nextVideo = nextCard.querySelector(".inline-reel-video");
      if (!nextVideo || typeof nextVideo.webkitEnterFullscreen !== "function") {
        return false;
      }

      if (typeof currentVideo.webkitExitFullscreen === "function") {
        try {
          currentVideo.webkitExitFullscreen();
        } catch (_err) {
          // Some WebKit builds do not expose a working exit hook.
        }
      }

      await activateCard(nextCard, {
        scrollIntoView: true,
        scrollAlignment: "start",
      });

      keepFullscreenOnAdvance = true;
      setControlsVisibility(nextVideo, true);
      try {
        nextVideo.webkitEnterFullscreen();
        return true;
      } catch (_err) {
        keepFullscreenOnAdvance = false;
        return false;
      }
    }

    async function activateCard(card, options = {}) {
      const {
        scrollIntoView = true,
        scrollAlignment = "center",
        preserveFullscreen = false,
      } = options;
      const video = card.querySelector(".inline-reel-video");
      if (!video) {
        return;
      }

      if (!preserveFullscreen) {
        resetFullscreenPlaybackSession();
      }

      const previousActiveVideo = activeCard
        ? activeCard.querySelector(".inline-reel-video")
        : null;
      rememberPreferredPlaybackState(previousActiveVideo);
      viewportPausedPlayback = false;
      searchFocusPausedPlayback = false;

      muteAndPauseOtherReels(card);

      activeCard = card;
      loadVideo(video);
      if (scrollIntoView) {
        scrollCardIntoView(card, { alignment: scrollAlignment });
      }

      setControlsVisibility(video, false);
      video.volume = preferredVolumeLevel;
      video.muted = preferredMutedState;
      syncCardState(card, true);
      setTrackStatus(activeStatusText || defaultStatus);

      if (isSearchInputFocused()) {
        searchFocusPausedPlayback = true;
        return;
      }

      try {
        await video.play();
        if (preserveFullscreen) {
          keepFullscreenOnAdvance = true;
          void enterVideoFullscreen(video);
        }
      } catch (_err) {
        if (!preferredMutedState) {
          video.muted = true;
        }
        syncCardState(card, true);
        try {
          await video.play();
          if (preserveFullscreen) {
            keepFullscreenOnAdvance = true;
            void enterVideoFullscreen(video);
          }
        } catch (_playErr) {
          // Controls remain available.
        }
      }
    }

    async function playNextReel(currentCard) {
      if (manualPlayback) return;
      if (isSearchInputFocused()) {
        pauseActiveCardPlaybackForSearchFocus();
        return;
      }

      if (pauseWhenOutOfView && !trackInViewport) {
        pauseActiveCardPlayback();
        return;
      }

      const currentVideo = currentCard
        ? currentCard.querySelector(".inline-reel-video")
        : null;
      rememberPreferredPlaybackState(currentVideo);
      viewportPausedPlayback = false;

      const keepFullscreen =
        keepFullscreenOnAdvance || isVideoPresentingFullscreen(currentVideo);
      const currentIndex = getPlaybackIndexForCard(currentCard);
      if (currentIndex === cards.length - 1) appendReelBatch();
      if (currentIndex < 0 || cards.length < 2) {
        return;
      }

      const nextCard = cards[(currentIndex + 1) % cards.length];
      if (!nextCard) {
        return;
      }

      if (currentVideo && currentVideo.webkitDisplayingFullscreen) {
        const transferredFullscreen = await transferWebkitFullscreenPlayback(
          currentVideo,
          nextCard,
        );
        if (transferredFullscreen) {
          return;
        }
      }

      if (keepFullscreen && currentVideo) {
        const continuedInFullscreen = await continueFullscreenPlayback(
          currentCard,
          currentVideo,
          nextCard,
        );
        if (continuedInFullscreen) {
          return;
        }
      }

      await activateCard(nextCard, {
        scrollIntoView: true,
        scrollAlignment: "start",
        preserveFullscreen: keepFullscreen,
      });
    }

    function scheduleThumbnailPriming() {
      // Real frame posters avoid downloading every clip just to paint a thumbnail.
      // Reels added without a generated poster retain the near-viewport fallback.
      let observer = typeof IntersectionObserver === "function"
        ? new IntersectionObserver((entries) => {
            entries.forEach(({ target, isIntersecting }) => {
              if (!isIntersecting) return;
              showPreview(target);
              observer.unobserve(target);
            });
          }, { rootMargin: window.catalogHeroReady ? "0px" : "220px", threshold: 0.01 })
        : null;
      function posterSource(video) {
        const pixels = video.getBoundingClientRect().width * (window.devicePixelRatio || 1);
        return (pixels <= 160 && video.dataset.posterSmall)
          || (pixels <= 320 && video.dataset.posterMedium)
          || video.dataset.poster;
      }
      function showPreview(video) {
        const card = video.closest(".inline-reel-card");
        if (video.dataset.poster) {
          loadPoster(video, card);
          if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
            card.classList.add("is-loaded");
          }
        } else if (!manualPlayback) {
          primeThumbnailFrame(video, card, true);
        }
      }
      function loadPoster(video, card) {
        // A poster belongs to an unstarted preview. Never replace the display
        // surface once a video source is attached, including paused playback.
        if (video.hasAttribute("src")) return;
        const source = posterSource(video);
        if (video.dataset.requestedPoster === source) return;
        video.dataset.requestedPoster = source;
        const poster = new Image();
        // Setting video.poster first starts a separate, normal-priority request.
        // Fetch the identical pixels at low priority, then reuse the cached image.
        poster.fetchPriority = "low";
        poster.onload = () => {
          if (video.dataset.requestedPoster !== source || video.hasAttribute("src")) return;
          video.poster = source;
          card.classList.add("is-loaded");
        };
        poster.onerror = () => {
          if (video.dataset.requestedPoster === source) {
            delete video.dataset.requestedPoster;
            if (!manualPlayback && !video.hasAttribute("src")) primeThumbnailFrame(video, card, true);
          }
        };
        poster.src = source;
      }
      function observePreview(video) {
        if (observer) observer.observe(video);
        else showPreview(video);
      }
      videos.forEach(observePreview);
      if (observer && window.catalogHeroReady) {
        window.catalogHeroReady.then(() => {
          observer.disconnect();
          observer = new IntersectionObserver((entries) => {
            entries.forEach(({ target, isIntersecting }) => {
              if (!isIntersecting) return;
              showPreview(target);
              observer.unobserve(target);
            });
          }, { rootMargin: "220px", threshold: 0.01 });
          videos.forEach(video => {
            if (!video.dataset.requestedPoster) observer.observe(video);
          });
        });
      }
      window.addEventListener("resize", () => {
        if (!track.isConnected) return;
        videos.forEach((video) => {
          if (video.dataset.requestedPoster && video.dataset.poster) {
            loadPoster(video, video.closest(".inline-reel-card"));
          }
        });
      }, { passive: true });
      return observePreview;
    }

    function bindReelVideo(video) {
      const card = video.closest(".inline-reel-card");
      if (!card) {
        return;
      }

      // Native controls remain available, but looping is handled by advancing to the next card.
      video.loop = false;
      initializeTouchVideoSound(video, manualPlayback
        ? () => activateCard(card, { scrollAlignment: "start" }) : null);

      // Register before autoplay or thumbnail observers can start loading media.
      // Poster completion is independent of whether a real video frame is ready.
      const revealVideoFrame = () => {
        if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
          card.classList.add("is-loaded");
        }
      };
      video.addEventListener("loadeddata", revealVideoFrame);
      video.addEventListener("playing", revealVideoFrame);
      revealVideoFrame();

      video.addEventListener("ended", () => {
        if (card !== activeCard) {
          return;
        }
        if (pauseWhenOutOfView && !trackInViewport) {
          video.pause();
          return;
        }
        if (manualPlayback) {
          setControlsVisibility(video, true);
          return;
        }
        if (typeof window.triggerScrollCueAttention === "function") {
          window.triggerScrollCueAttention(track);
        }
        void playNextReel(card);
      });

      video.addEventListener("volumechange", () => {
        if (card !== activeCard) {
          return;
        }

        const volumeChangeRequestedWhileMuted =
          video.volume !== preferredVolumeLevel && video.muted && video.volume > 0;
        if (volumeChangeRequestedWhileMuted) {
          video.muted = false;
        }

        rememberPreferredPlaybackState(video);
      });

      video.addEventListener("webkitbeginfullscreen", () => {
        if (card !== activeCard) {
          return;
        }

        keepFullscreenOnAdvance = true;
        setControlsVisibility(video, true);
      });

      video.addEventListener("webkitendfullscreen", () => {
        if (card !== activeCard || isNearPlaybackEnd(video)) {
          return;
        }

        keepFullscreenOnAdvance = false;
        scheduleControlsHide(video, 120);
        void syncInlineCardFromFullscreenExit();
      });

      syncCardState(card, false);
    }
    videos.forEach(bindReelVideo);
    const observePreview = scheduleThumbnailPriming();

    function appendReelBatch() {
      if (!pending?.content?.firstElementChild) return;
      const batch = [...pending.content.children].slice(0, 12);
      for (const card of batch) {
        track.insertBefore(card, pending);
        cards.push(card);
        const video = card.querySelector(".inline-reel-video");
        videos.push(video);
        bindReelVideo(video);
        bindReelHover(card);
        observePreview(video);
      }
      queueScrollCueRefresh();
    }

    if (pending?.content?.firstElementChild) {
      track.addEventListener("scroll", () => {
        const remaining = track.scrollWidth - track.clientWidth - track.scrollLeft;
        if (remaining <= track.clientWidth) appendReelBatch();
      }, { passive: true });
    }

    function autoActivateFirstCard() {
      const firstCard = cards[0];
      const firstVideo = firstCard
        ? firstCard.querySelector(".inline-reel-video")
        : null;
      if (!firstCard || !firstVideo) {
        return;
      }

      syncCardState(firstCard, true);
      activeCard = firstCard;
      if (isSearchInputFocused()) {
        searchFocusPausedPlayback = true;
        return;
      }
      playMuted(firstVideo);
    }

    track.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target) {
        return;
      }

      const card = target.closest(".inline-reel-card");
      if (!card) {
        return;
      }

      if (card === activeCard) {
        revealControlsForCard(card, { autoHide: !supportsHover });
        return;
      }

      void activateCard(card, { scrollAlignment: "start" });
    });

    track.addEventListener("keydown", (event) => {
      const card =
        event.target instanceof Element
          ? event.target.closest(".inline-reel-card")
          : null;
      if (!card) {
        return;
      }

      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        if (card === activeCard && !(manualPlayback && card.querySelector("video").paused)) {
          revealControlsForCard(card, { autoHide: false });
          return;
        }
        void activateCard(card, { scrollAlignment: "start" });
      }
    });

    track.addEventListener("focusin", (event) => {
      const card =
        event.target instanceof Element
          ? event.target.closest(".inline-reel-card")
          : null;
      if (!card) {
        return;
      }

      revealControlsForCard(card, { autoHide: false });
    });

    track.addEventListener("focusout", (event) => {
      const card =
        event.target instanceof Element
          ? event.target.closest(".inline-reel-card")
          : null;
      if (!card || card !== activeCard) {
        return;
      }

      const nextTarget = event.relatedTarget;
      if (nextTarget instanceof Element && card.contains(nextTarget)) {
        return;
      }

      scheduleControlsHide(card.querySelector(".inline-reel-video"), 120);
    });

    track.addEventListener("ce:scroll-cue-activate-visible", (event) => {
      if (manualPlayback) return;
      const direction =
        event instanceof CustomEvent &&
        event.detail &&
        event.detail.direction === "left"
          ? "left"
          : "right";
      const nextCard = getScrollCueTargetCard(direction);
      if (!nextCard || nextCard === activeCard) {
        resumeDeferredPlayback();
        return;
      }

      void activateCard(nextCard, { scrollAlignment: "start" });
    });

    track.addEventListener(
      "pointermove",
      (event) => {
        if (!supportsHover) {
          return;
        }

        const card =
          event.target instanceof Element
            ? event.target.closest(".inline-reel-card")
            : null;
        if (!card || card !== activeCard) {
          return;
        }

        revealControlsForCard(card, { autoHide: false });
      },
      { passive: true },
    );

    track.addEventListener(
      "touchstart",
      (event) => {
        const card =
          event.target instanceof Element
            ? event.target.closest(".inline-reel-card")
            : null;
        if (!card || card !== activeCard) {
          return;
        }

        revealControlsForCard(card, { autoHide: true });
      },
      { passive: true },
    );

    function bindReelHover(card) {
      if (supportsHover) {
        card.addEventListener("mouseenter", () => {
          if (card === activeCard) {
            revealControlsForCard(card, { autoHide: false });
            return;
          }

          if (!manualPlayback) void activateCard(card, { scrollIntoView: false });
        });

        card.addEventListener("mouseleave", () => {
          if (card !== activeCard) {
            return;
          }

          scheduleControlsHide(card.querySelector(".inline-reel-video"), 120);
        });
      }
    }
    cards.forEach(bindReelHover);

    if (enableArrowNav) {
      document.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") {
          return;
        }

        const currentIndex = activeCard ? cards.indexOf(activeCard) : -1;
        const startIndex = currentIndex >= 0 ? currentIndex : 0;
        const direction = event.key === "ArrowRight" ? 1 : -1;
        if (direction > 0 && startIndex === cards.length - 1) appendReelBatch();
        const nextIndex =
          (startIndex + direction + cards.length) % cards.length;
        const nextCard = cards[nextIndex];
        if (!nextCard) {
          return;
        }

        nextCard.focus({ preventScroll: true });
        if (manualPlayback) return;
        void activateCard(nextCard, { scrollAlignment: "start" });
      });
    }

    document.addEventListener("fullscreenchange", () => {
      const activeVideo = activeCard
        ? activeCard.querySelector(".inline-reel-video")
        : null;
      if (activeVideo && document.fullscreenElement === activeVideo) {
        keepFullscreenOnAdvance = true;
        setControlsVisibility(activeVideo, true);
        return;
      }

      if (!document.fullscreenElement && !isNearPlaybackEnd(activeVideo)) {
        keepFullscreenOnAdvance = false;
        scheduleControlsHide(activeVideo, 120);
        void syncInlineCardFromFullscreenExit();
      }
    });

    document.addEventListener(
      "focusin",
      (event) => {
        if (!isSearchInputTarget(event.target)) {
          return;
        }

        pauseActiveCardPlaybackForSearchFocus();
      },
      true,
    );

    document.addEventListener(
      "focusout",
      (event) => {
        if (!isSearchInputTarget(event.target)) {
          return;
        }

        const nextTarget = event.relatedTarget;
        if (isSearchInputTarget(nextTarget)) {
          return;
        }

        window.setTimeout(() => {
          resumeDeferredPlayback();
        }, 0);
      },
      true,
    );

    setTrackStatus(defaultStatus);
    setupViewportPauseGuard();
    function startVisibleAutoplay() {
      // Observe current visibility after the hero is ready, rather than acting
      // on an earlier observation if the visitor has already scrolled away.
      if (manualPlayback || activeCard) return;
      if (typeof IntersectionObserver === "function") {
        const startThreshold = pauseWhenOutOfView ? 0.2 : 0.01;
        const startObserver = new IntersectionObserver((entries) => {
          if (!entries.some((entry) => entry.isIntersecting && entry.intersectionRatio >= startThreshold)) return;
          if (!activeCard) autoActivateFirstCard();
          startObserver.disconnect();
        }, { threshold: startThreshold });
        startObserver.observe(track);
      } else {
        autoActivateFirstCard();
      }
    }
    // Allow posters and critical page resources to paint before requesting video.
    // Explicit play remains available while the page is loading.
    if (!manualPlayback) {
      const pageLoaded = document.readyState === "complete"
        ? Promise.resolve()
        : new Promise(resolve => window.addEventListener("load", resolve, { once: true }));
      Promise.all([pageLoaded, window.catalogHeroReady]).then(() => {
        window.setTimeout(startVisibleAutoplay, 1500);
      });
    }
    queueScrollCueRefresh();
  }

  window.initializeInlineReelTrack = initializeInlineReelTrack;
})();
