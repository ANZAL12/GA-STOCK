import React, { useCallback, useEffect, useRef, useState } from "react";

interface StartupIntroProps {
  src?: string;
}

const isStartupRoute = (): boolean => {
  if (typeof window === "undefined") return false;
  const path = window.location.pathname.replace(/\/+$/, "") || "/";
  return path === "/" || path === "/login";
};

export const StartupIntro: React.FC<StartupIntroProps> = ({
  src = "/gemini_generated_video_f2b55850.mp4",
}) => {
  const [visible, setVisible] = useState<boolean>(() => isStartupRoute());
  const [fadingOut, setFadingOut] = useState(false);
  const [ready, setReady] = useState(false);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const dismissedRef = useRef(false);

  const dismiss = useCallback(() => {
    if (dismissedRef.current) return;
    dismissedRef.current = true;
    setFadingOut(true);
    setTimeout(() => {
      setVisible(false);
    }, 500);
  }, []);

  useEffect(() => {
    if (!visible) return;

    const video = videoRef.current;
    if (video) {
      video.muted = true;
      video.playbackRate = 2.0;
      const playPromise = video.play();
      if (playPromise !== undefined) {
        playPromise.catch(() => {
          dismiss();
        });
      }
    }

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" || e.key === "Enter" || e.key === " ") {
        dismiss();
      }
    };
    window.addEventListener("keydown", onKeyDown);

    // Failsafe cap so startup never stalls
    const fallbackTimer = setTimeout(() => {
      dismiss();
    }, 6500);

    return () => {
      window.removeEventListener("keydown", onKeyDown);
      clearTimeout(fallbackTimer);
    };
  }, [dismiss, visible]);

  if (!visible) return null;

  return (
    <div
      onClick={dismiss}
      className={`fixed inset-0 z-[9999] bg-[#F8FAFC] flex flex-col items-center justify-center transition-opacity duration-500 ease-out select-none cursor-pointer ${
        fadingOut ? "opacity-0 pointer-events-none" : "opacity-100"
      }`}
      aria-label="Global Agencies startup splash"
    >
      {/* Seamless stage: high contrast + multiply blend eliminates backdrop without fading logo edges */}
      <div
        className={`relative w-[380px] sm:w-[540px] md:w-[660px] aspect-[4/3] overflow-hidden flex items-center justify-center transition-opacity duration-300 pointer-events-none ${
          ready ? "opacity-100" : "opacity-0"
        }`}
        style={{
          maskImage:
            "radial-gradient(closest-side at 50% 49%, black 80%, transparent 99%)",
          WebkitMaskImage:
            "radial-gradient(closest-side at 50% 49%, black 80%, transparent 99%)",
        }}
      >
        <video
          ref={videoRef}
          src={src}
          autoPlay
          muted
          playsInline
          preload="auto"
          disablePictureInPicture
          controlsList="nodownload nofullscreen noremoteplayback"
          onLoadedData={() => {
            if (videoRef.current) {
              videoRef.current.playbackRate = 2.0;
            }
            setReady(true);
          }}
          onEnded={dismiss}
          onError={dismiss}
          className="w-full h-full object-cover scale-[1.22] object-[50%_49%] mix-blend-multiply brightness-[1.03] contrast-[1.18] saturate-[1.18] pointer-events-none"
        />
      </div>

      {/* Subtle enterprise footer */}
      <div className="mt-1 flex flex-col items-center gap-1.5 text-center pointer-events-none">
        <span className="text-[11px] font-semibold uppercase tracking-[0.22em] text-slate-400">
          Warehouse Management System
        </span>
      </div>
    </div>
  );
};
