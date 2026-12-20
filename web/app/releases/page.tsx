import { Suspense } from "react";
import { Releases } from "@/components/releases";

export const metadata = { title: "Release checks" };
export default function Page() { return <Suspense><Releases /></Suspense>; }
