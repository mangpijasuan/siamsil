import Image from "next/image";

// Monochrome S emblem + angular SIAMSIL wordmark; no subtitle or extra colors.
const FILES = {
  white: "/siamsil-lockup-white.svg",
  navy: "/siamsil-lockup-navy.svg",
} as const;

// variant "auto" follows the appearance: the white mark in Dark, the navy mark in Light (CSS switches them, so no flash).
export default function BrandWordmark({ variant = "white" }: { variant?: keyof typeof FILES | "auto" }) {
  if (variant === "auto") {
    return (
      <>
        <span className="wm-light-only"><BrandWordmark variant="navy" /></span>
        <span className="wm-dark-only"><BrandWordmark variant="white" /></span>
      </>
    );
  }
  return (
    <span className="brand-lockup">
      <Image className="brand-wordmark" src={FILES[variant]} alt="Siamsil" width={1240} height={280} priority unoptimized />
    </span>
  );
}
