import type { Metadata } from "next";
import BottomNav from "@/components/BottomNav";
import SidebarNav from "@/components/SidebarNav";

export const metadata: Metadata = { title: { absolute: "404: This page could not be found." } };

// Unmatched URLs are not inside any route group, so the public shell is added here; before the route-group change the
// root layout supplied it. The message matches the framework's default 404. Private areas (the owner's Studio) do not
// use this page for their own routes.
export default function NotFound() {
  return (
    <>
      <SidebarNav>
        <div
          style={{
            fontFamily: 'system-ui,"Segoe UI",Roboto,Helvetica,Arial,sans-serif,"Apple Color Emoji","Segoe UI Emoji"',
            height: "100vh", textAlign: "center", display: "flex", flexDirection: "column", alignItems: "center",
            justifyContent: "center",
          }}
        >
          <div>
            <h1 style={{ display: "inline-block", margin: "0 20px 0 0", padding: "0 23px 0 0", fontSize: 24, fontWeight: 500, verticalAlign: "top", lineHeight: "49px", borderRight: "1px solid rgba(128,128,128,.4)" }}>404</h1>
            <div style={{ display: "inline-block" }}>
              <h2 style={{ fontSize: 14, fontWeight: 400, lineHeight: "49px", margin: 0 }}>This page could not be found.</h2>
            </div>
          </div>
        </div>
      </SidebarNav>
      <BottomNav />
    </>
  );
}
