import Link from "next/link";

export default function AccountAvailability({ mode }: { mode: "signin" | "signup" }) {
  return (
    <section className="account-availability" aria-labelledby="account-heading">
      <p className="account-eyebrow">SIAMSIL ACCOUNT</p>
      <h1 id="account-heading">{mode === "signin" ? "Sign in" : "Sign up"}</h1>
      <p>Siamsil accounts are not available yet. You can continue using the free language tools and your private browser-local workspace without an account.</p>
      <div className="account-actions">
        <Link href="/workspace">Open my workspace</Link>
        <Link href="/">Continue as a guest</Link>
      </div>
    </section>
  );
}
