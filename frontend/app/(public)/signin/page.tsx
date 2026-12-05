import type { Metadata } from "next";
import AccountAvailability from "@/components/AccountAvailability";

export const metadata: Metadata = { title: "Sign in", robots: { index: false } };

export default function SignInPage() {
  return <AccountAvailability mode="signin" />;
}
