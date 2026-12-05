import type { Metadata } from "next";
import AccountAvailability from "@/components/AccountAvailability";

export const metadata: Metadata = { title: "Sign up", robots: { index: false } };

export default function SignUpPage() {
  return <AccountAvailability mode="signup" />;
}
