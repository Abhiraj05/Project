"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { motion } from "framer-motion";
import axios from "axios";
import Loader from "@/components/Loader";
import Toast from "@/components/Toast";

const travelInterests = [
  "Adventure",
  "Culture",
  "Food",
  "Beaches",
  "Nature",
  "Relaxation",
];

const budgetOptions = ["Budget", "Mid-range", "Premium", "Luxury"];
const travelCompanies = ["Solo", "Partner", "Friends", "Family"];
const tripDurations = [
  "Weekend (1-3 days)",
  "Short trip (4-7 days)",
  "One to two weeks",
  "More than two weeks",
];

export default function PreferencesPage() {
  const router = useRouter();
  const [checkingAuth, setCheckingAuth] = useState(true);
  const [saving, setSaving] = useState(false);
  const [selectedInterests, setSelectedInterests] = useState([]);
  const [formData, setFormData] = useState({
    budget_preference: "",
    travel_company: "",
    trip_duration: "",
    destination_preference: "",
  });
  const [toast, setToast] = useState({
    show: false,
    message: "",
    type: "info",
  });

  useEffect(() => {
    if (!localStorage.getItem("access_token")) {
      router.replace("/signin");
      return;
    }

    const timeoutId = window.setTimeout(() => setCheckingAuth(false), 0);
    return () => window.clearTimeout(timeoutId);
  }, [router]);

  const showToast = (message, type = "info") => {
    setToast({ show: true, message, type });
  };

  const toggleInterest = (interest) => {
    setSelectedInterests((current) =>
      current.includes(interest)
        ? current.filter((item) => item !== interest)
        : [...current, interest],
    );
  };

  const handleSubmit = async (event) => {
    event.preventDefault();
    if (saving) return;

    if (
      !formData.budget_preference ||
      !formData.travel_company ||
      !formData.trip_duration
    ) {
      showToast("Please choose your budget, travel group, and trip duration.", "error");
      return;
    }

    const apiUrl = process.env.NEXT_PUBLIC_API_URL;
    const token = localStorage.getItem("access_token");
    if (!apiUrl) {
      showToast("API URL is not configured.", "error");
      return;
    }
    if (!token) {
      localStorage.removeItem("access_token");
      router.replace("/signin");
      return;
    }

    setSaving(true);
    try {
      // POST /preferences/: save onboarding preferences and request recommendations.
      await axios.post(
        `${apiUrl}/preferences/`,
        {
          ...formData,
          travel_interests: selectedInterests,
        },
        { headers: { Authorization: `Bearer ${token}` } },
      );
      router.replace("/dashboard");
    } catch (error) {
      const detail =
        error.response?.data?.detail ||
        error.response?.data?.message ||
        error.message;
      if (error.response?.status === 401 || error.response?.status === 403) {
        localStorage.removeItem("access_token");
        router.replace("/signin");
        return;
      }
      showToast(
        typeof detail === "string"
          ? detail
          : "Unable to save your preferences. Please try again.",
        "error",
      );
    } finally {
      setSaving(false);
    }
  };

  if (checkingAuth) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-slate-950">
        <Loader />
      </main>
    );
  }

  return (
    <>
      <Toast
        show={toast.show}
        message={toast.message}
        type={toast.type}
        onClose={() => setToast((current) => ({ ...current, show: false }))}
        duration={3500}
      />
      <main className="relative min-h-screen overflow-hidden bg-slate-950 px-5 py-10 text-white sm:px-8">
        <div className="pointer-events-none absolute left-1/2 top-0 h-96 w-160 -translate-x-1/2 rounded-full bg-blue-500/10 blur-[120px]" />
        <div className="relative mx-auto max-w-3xl">
          <header className="mb-10 flex items-center justify-between">
            <Link href="/" className="inline-flex items-center gap-2 text-xl font-bold">
              <span className="flex h-10 w-10 items-center justify-center rounded-xl bg-blue-500">
                ✈
              </span>
              <span>
                Travel<span className="text-blue-400">AI</span>
              </span>
            </Link>
            <span className="text-sm text-slate-400">Step 1 of 1</span>
          </header>

          <motion.section
            initial={{ opacity: 0, y: 18 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.45 }}
            className="rounded-3xl border border-white/10 bg-slate-900/80 p-6 shadow-2xl shadow-blue-950/20 backdrop-blur-xl sm:p-10"
          >
            <div className="mb-9">
              <p className="text-sm font-semibold uppercase tracking-[0.2em] text-blue-400">
                Make it yours
              </p>
              <h1 className="mt-3 text-3xl font-bold tracking-tight sm:text-4xl">
                What does your perfect trip look like?
              </h1>
              <p className="mt-3 max-w-2xl text-sm leading-6 text-slate-400">
                Tell us a little about how you like to travel. We&apos;ll use
                these preferences to personalize destination recommendations.
              </p>
            </div>

            <form onSubmit={handleSubmit} className="space-y-8">
              <fieldset>
                <legend className="mb-3 text-sm font-semibold text-slate-200">
                  What are you interested in?
                  <span className="ml-2 font-normal text-slate-500">Choose any</span>
                </legend>
                <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                  {travelInterests.map((interest) => {
                    const selected = selectedInterests.includes(interest);
                    return (
                      <label
                        key={interest}
                        className={`flex cursor-pointer items-center gap-3 rounded-xl border px-4 py-3 text-sm transition ${
                          selected
                            ? "border-blue-400/70 bg-blue-500/10 text-white"
                            : "border-white/10 bg-white/3 text-slate-300 hover:border-white/20"
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={selected}
                          onChange={() => toggleInterest(interest)}
                          className="accent-blue-500"
                        />
                        {interest}
                      </label>
                    );
                  })}
                </div>
              </fieldset>

              <div className="grid gap-6 sm:grid-cols-2">
                <label className="block text-sm font-semibold text-slate-200">
                  What&apos;s your budget style?
                  <select
                    value={formData.budget_preference}
                    onChange={(event) =>
                      setFormData((current) => ({
                        ...current,
                        budget_preference: event.target.value,
                      }))
                    }
                    className="mt-3 w-full rounded-xl border border-white/10 bg-slate-950 px-4 py-3 font-normal text-white outline-none focus:border-blue-400"
                    required
                  >
                    <option value="" disabled>
                      Select a budget
                    </option>
                    {budgetOptions.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="block text-sm font-semibold text-slate-200">
                  Who do you usually travel with?
                  <select
                    value={formData.travel_company}
                    onChange={(event) =>
                      setFormData((current) => ({
                        ...current,
                        travel_company: event.target.value,
                      }))
                    }
                    className="mt-3 w-full rounded-xl border border-white/10 bg-slate-950 px-4 py-3 font-normal text-white outline-none focus:border-blue-400"
                    required
                  >
                    <option value="" disabled>
                      Select your travel group
                    </option>
                    {travelCompanies.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="block text-sm font-semibold text-slate-200">
                  How long are your trips usually?
                  <select
                    value={formData.trip_duration}
                    onChange={(event) =>
                      setFormData((current) => ({
                        ...current,
                        trip_duration: event.target.value,
                      }))
                    }
                    className="mt-3 w-full rounded-xl border border-white/10 bg-slate-950 px-4 py-3 font-normal text-white outline-none focus:border-blue-400"
                    required
                  >
                    <option value="" disabled>
                      Select a duration
                    </option>
                    {tripDurations.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="block text-sm font-semibold text-slate-200">
                  Any destination in mind?
                  <input
                    type="text"
                    value={formData.destination_preference}
                    onChange={(event) =>
                      setFormData((current) => ({
                        ...current,
                        destination_preference: event.target.value,
                      }))
                    }
                    placeholder="A city, country, region, or leave blank"
                    maxLength={120}
                    className="mt-3 w-full rounded-xl border border-white/10 bg-slate-950 px-4 py-3 font-normal text-white outline-none placeholder:text-slate-600 focus:border-blue-400"
                  />
                </label>
              </div>

              <div className="flex flex-col-reverse gap-3 border-t border-white/10 pt-6 sm:flex-row sm:items-center sm:justify-between">
                <p className="text-xs leading-5 text-slate-500">
                  You can update these preferences later in your profile.
                </p>
                <button
                  type="submit"
                  disabled={saving}
                  className="rounded-xl bg-blue-500 px-7 py-3.5 text-sm font-semibold text-white transition hover:bg-blue-400 disabled:cursor-not-allowed disabled:opacity-60"
                >
                  {saving ? "Saving preferences..." : "Save and explore"}
                </button>
              </div>
            </form>
          </motion.section>
        </div>
      </main>
    </>
  );
}
