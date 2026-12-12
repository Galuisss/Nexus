function canInnerScrollUp(target, boundary) {
  if (typeof Element === 'undefined') return false;
  let node = target instanceof Element ? target : target?.parentElement;
  while (node && node !== boundary) {
    if (node.scrollTop > 0 && node.scrollHeight > node.clientHeight) {
      const overflowY = typeof getComputedStyle === 'function' ? getComputedStyle(node).overflowY : 'auto';
      if (overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay') return true;
    }
    node = node.parentElement;
  }
  return false;
}

export function bindScrollTopLoad(scroller, {
  canLoad,
  load,
  onError,
  threshold = 120,
  touchPullThreshold = 24,
  cooldownMs = 180,
  errorCooldownMs = 1500,
  now = () => Date.now(),
}) {
  let lastTop = scroller.scrollTop;
  let inFlight = false;
  let nextAllowedAt = 0;
  let touchStartY = null;
  let touchTarget = null;
  let touchTriggered = false;

  const trigger = () => {
    if (inFlight || now() < nextAllowedAt || !canLoad()) return;
    inFlight = true;
    Promise.resolve()
      .then(() => load())
      .then(
        () => {
          lastTop = scroller.scrollTop;
          nextAllowedAt = now() + cooldownMs;
        },
        error => {
          lastTop = scroller.scrollTop;
          nextAllowedAt = now() + errorCooldownMs;
          onError?.(error);
        },
      )
      .finally(() => {
        inFlight = false;
      });
  };

  const onScroll = () => {
    const top = scroller.scrollTop;
    const movedUp = top < lastTop;
    lastTop = top;
    if (movedUp && top <= threshold && scroller.scrollHeight > scroller.clientHeight + 1) {
      trigger();
    }
  };

  const onWheel = event => {
    if (event.deltaY < 0 && scroller.scrollTop <= threshold && !canInnerScrollUp(event.target, scroller)) {
      trigger();
    }
  };

  const onTouchStart = event => {
    if (event.touches?.length === 1) {
      touchStartY = event.touches[0].clientY;
      touchTarget = event.target;
      touchTriggered = false;
    } else {
      touchStartY = null;
      touchTarget = null;
    }
  };

  const onTouchMove = event => {
    if (touchStartY == null || touchTriggered || event.touches?.length !== 1) return;
    const dy = event.touches[0].clientY - touchStartY;
    if (dy > touchPullThreshold && scroller.scrollTop <= threshold && !canInnerScrollUp(touchTarget, scroller)) {
      touchTriggered = true;
      trigger();
    }
  };

  const onTouchEnd = () => {
    touchStartY = null;
    touchTarget = null;
    touchTriggered = false;
  };

  scroller.addEventListener('scroll', onScroll, { passive: true });
  scroller.addEventListener('wheel', onWheel, { passive: true });
  scroller.addEventListener('touchstart', onTouchStart, { passive: true });
  scroller.addEventListener('touchmove', onTouchMove, { passive: true });
  scroller.addEventListener('touchend', onTouchEnd, { passive: true });
  scroller.addEventListener('touchcancel', onTouchEnd, { passive: true });

  return {
    reset() {
      lastTop = scroller.scrollTop;
      nextAllowedAt = 0;
    },
    destroy() {
      scroller.removeEventListener('scroll', onScroll);
      scroller.removeEventListener('wheel', onWheel);
      scroller.removeEventListener('touchstart', onTouchStart);
      scroller.removeEventListener('touchmove', onTouchMove);
      scroller.removeEventListener('touchend', onTouchEnd);
      scroller.removeEventListener('touchcancel', onTouchEnd);
    },
  };
}
