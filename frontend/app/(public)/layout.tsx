import BottomNav from "@/components/BottomNav";
import SidebarNav from "@/components/SidebarNav";

// The public site shell. It lives in a route group, so URLs are unchanged, and keeping it out of the root layout lets
// private areas (the owner's Studio) have their own layout without inheriting public navigation.
export default function PublicLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <>
      <SidebarNav>{children}</SidebarNav>
      <BottomNav />
    </>
  );
}
