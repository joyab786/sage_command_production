import type { Metadata } from "next";
import { Inter, Geist_Mono } from "next/font/google";
import "./globals.css";

// Load Google fonts once at the root layout and expose them as CSS variables.
const inter = Inter({
  variable: "--font-inter",
  subsets: ["latin"],
  display: "swap",
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

// Global HTML document metadata displayed in the browser tab and previews.
export const metadata: Metadata = {
  title: "SageCommand OS // V2.0 — AI Command Center",
  description: "Next-generation LangGraph-orchestrated Omni-Agent COO and Command Center for industrial operations management.",
};

// Next.js App Router root layout wrapping every rendered page in shared font and body styling.
export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      className={`${inter.variable} ${geistMono.variable} h-full antialiased`}
      suppressHydrationWarning
    >
      <body className="min-h-full flex flex-col font-[family-name:var(--font-inter)]">{children}</body>
    </html>
  );
}
