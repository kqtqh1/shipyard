import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Shipyard — DevOps control center",
  description: "Shipyard dashboard: activity, pull request traces, approvals and policy.",
};

// Sets the saved theme before the first paint, so a light-mode user never sees a dark flash.
const themeScript = `try{var t=localStorage.getItem('shipyard-theme');document.documentElement.dataset.theme=(t==='light'||t==='dark')?t:'dark'}catch(e){document.documentElement.dataset.theme='dark'}`;

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" data-theme="dark" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
      </head>
      <body>{children}</body>
    </html>
  );
}
