"use client";

import Link from "next/link";
import { useState } from "react";
import { useRouter } from "next/navigation";
import { motion } from "framer-motion";
import Loader from "@/components/Loader";
import Toast from "@/components/Toast";
import axios from "axios";

export default function SignUp() {
  const router = useRouter();
  const [showPassword, setShowPassword] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const [formData, setFormData] = useState({
    fullname: "",
    email: "",
    password: "",
  });

  const [agreedToTerms, setAgreedToTerms] = useState(false);

  const handleNavigate = (route) => {
    setLoading(true);
    setTimeout(() => {
      setLoading(false);
      router.push(route);
    }, 2000);
  };

  const [toast, setToast] = useState({
    show: false,
    message: "",
    type: "info",
  });

  const showToast = (message, type = "info") => {
    setToast({
      show: true,
      message,
      type,
    });
  };

  const closeToast = () => {
    setToast((prev) => ({
      ...prev,
      show: false,
    }));
  };

  const handleChange = (e) => {
    const { name, value } = e.target;

    setFormData((prev) => ({
      ...prev,
      [name]: value,
    }));
  };

  const handleSubmit = async (e) => {
    e.preventDefault();

    if (submitting) return;

    const fullname = formData.fullname.trim();
    const email = formData.email.trim();
    const password = formData.password;

    if (!fullname) {
      showToast("Please enter your full name.", "error");
      return;
    }

    if (fullname.length < 2) {
      showToast("Full name must contain at least 2 characters.", "error");
      return;
    }

    const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

    if (!email) {
      showToast("Please enter your email address.", "error");
      return;
    }

    if (!emailRegex.test(email)) {
      showToast("Please enter a valid email address.", "error");
      return;
    }

    if (!password) {
      showToast("Please enter a password.", "error");
      return;
    }

    if (password.length < 8) {
      showToast("Password must be at least 8 characters long.", "error");
      return;
    }

    if (
      !/[A-Z]/.test(password) ||
      !/[a-z]/.test(password) ||
      !/\d/.test(password)
    ) {
      showToast(
        "Use uppercase, lowercase, and a number in your password.",
        "error",
      );
      return;
    }

    if (!agreedToTerms) {
      showToast(
        "Please accept the Terms of Service and Privacy Policy.",
        "error",
      );
      return;
    }

    setSubmitting(true);

    try {
      // POST /auth/signup: create the account and receive its access token.
      const response = await axios.post(
        `${process.env.NEXT_PUBLIC_API_URL}/auth/signup`,
        {
          name: formData.fullname.trim(),
          email: formData.email.trim().toLowerCase(),
          password: formData.password,
        },
      );

      if (response.data?.access_token) {
        localStorage.setItem("access_token", response.data.access_token);
      }

      showToast(
        response.data?.message || "Account created successfully.",
        "success",
      );

      setTimeout(() => {
        router.push("/preferences");
      }, 900);
    } catch (error) {
      const message =
        error.response?.data?.detail ||
        error.response?.data?.message ||
        error.message ||
        "Unable to create your account. Please try again.";

      showToast(
        Array.isArray(message)
          ? message.map((item) => item.msg).join(", ")
          : message,
        "error",
      );
    } finally {
      setSubmitting(false);
    }
  };
  const containerVariants = {
    hidden: { opacity: 0, y: 25 },
    visible: {
      opacity: 1,
      y: 0,
      transition: {
        duration: 0.65,
        ease: "easeOut",
        staggerChildren: 0.12,
      },
    },
  };

  const itemVariants = {
    hidden: { opacity: 0, y: 18 },
    visible: {
      opacity: 1,
      y: 0,
      transition: { duration: 0.5, ease: "easeOut" },
    },
  };

  return (
    <>
      <Toast
        show={toast.show}
        message={toast.message}
        type={toast.type}
        onClose={closeToast}
        duration={3000}
      />
      {loading && <Loader />}

      {!loading && (
        <main className="relative min-h-screen overflow-hidden bg-slate-950 text-white">
          <motion.div
            animate={{
              scale: [1, 1.12, 1],
              opacity: [0.4, 0.7, 0.4],
            }}
            transition={{
              duration: 8,
              repeat: Infinity,
              ease: "easeInOut",
            }}
            className="pointer-events-none absolute left-1/2 top-0 h-125 w-175 -translate-x-1/2 rounded-full bg-blue-500/10 blur-[120px]"
          />

          <motion.div
            animate={{
              x: [0, 20, 0],
              y: [0, 15, 0],
            }}
            transition={{
              duration: 10,
              repeat: Infinity,
              ease: "easeInOut",
            }}
            className="pointer-events-none absolute bottom-0 right-0 h-87.5 w-87.5 rounded-full bg-indigo-500/10 blur-[120px]"
          />

          <div className="relative flex min-h-screen items-center justify-center px-6 py-12">
            <motion.div
              variants={containerVariants}
              initial="hidden"
              animate="visible"
              className="w-full max-w-md"
            >
              <motion.div variants={itemVariants} className="mb-8 text-center">
                <motion.div
                  whileHover={{ scale: 1.05 }}
                  whileTap={{ scale: 0.96 }}
                  className="inline-block"
                >
                  <Link href="/" className="inline-flex items-center gap-2">
                    <motion.div
                      whileHover={{ rotate: -10, scale: 1.08 }}
                      transition={{ type: "spring", stiffness: 300 }}
                      className="flex h-10 w-10 items-center justify-center rounded-xl bg-blue-500 shadow-lg shadow-blue-500/20"
                    >
                      ✈
                    </motion.div>

                    <span className="text-xl font-bold">
                      Travel<span className="text-blue-400">AI</span>
                    </span>
                  </Link>
                </motion.div>

                <motion.h1
                  variants={itemVariants}
                  className="mt-8 text-3xl font-bold tracking-tight"
                >
                  Start your journey
                </motion.h1>

                <motion.p
                  variants={itemVariants}
                  className="mt-2 text-sm text-slate-400"
                >
                  Create an account and let AI plan your next adventure.
                </motion.p>
              </motion.div>
              <motion.div
                variants={itemVariants}
                whileHover={{
                  borderColor: "rgba(96, 165, 250, 0.22)",
                }}
                transition={{ duration: 0.3 }}
                className="rounded-2xl border border-white/10 bg-slate-900/80 p-8 shadow-2xl shadow-blue-950/20 backdrop-blur-xl"
              >
                <form onSubmit={handleSubmit} className="space-y-5">
                  <motion.div variants={itemVariants}>
                    <label className="mb-2 block text-sm font-medium text-slate-300">
                      Full name
                    </label>

                    <input
                      type="text"
                      name="fullname"
                      value={formData.fullname}
                      onChange={handleChange}
                      autoComplete="name"
                      placeholder="John Doe"
                      className="w-full rounded-xl border border-white/10 bg-white/5 px-4 py-3 text-sm outline-none transition duration-300 placeholder:text-slate-600 focus:border-blue-400 focus:bg-white/[0.07] focus:ring-2 focus:ring-blue-400/20"
                    />
                  </motion.div>

                  <motion.div variants={itemVariants}>
                    <label className="mb-2 block text-sm font-medium text-slate-300">
                      Email address
                    </label>

                    <input
                      type="email"
                      name="email"
                      value={formData.email}
                      onChange={handleChange}
                      autoComplete="email"
                      placeholder="you@example.com"
                      className="w-full rounded-xl border border-white/10 bg-white/5 px-4 py-3 text-sm outline-none transition duration-300 placeholder:text-slate-600 focus:border-blue-400 focus:bg-white/[0.07] focus:ring-2 focus:ring-blue-400/20"
                    />
                  </motion.div>

                  <motion.div variants={itemVariants}>
                    <label className="mb-2 block text-sm font-medium text-slate-300">
                      Password
                    </label>

                    <div className="relative">
                      <input
                        type={showPassword ? "text" : "password"}
                        name="password"
                        value={formData.password}
                        onChange={handleChange}
                        autoComplete="new-password"
                        placeholder="Create a strong password"
                        className="w-full rounded-xl border border-white/10 bg-white/5 px-4 py-3 pr-16 text-sm outline-none transition duration-300 placeholder:text-slate-600 focus:border-blue-400 focus:bg-white/[0.07] focus:ring-2 focus:ring-blue-400/20"
                      />

                      <motion.button
                        type="button"
                        whileTap={{ scale: 0.9 }}
                        onClick={() => setShowPassword(!showPassword)}
                        className="absolute right-4 top-1/2 -translate-y-1/2 text-xs text-slate-500 transition-colors duration-300 hover:text-blue-400"
                      >
                        {showPassword ? "◉" : "○"}
                      </motion.button>
                    </div>
                  </motion.div>

                  <motion.label
                    variants={itemVariants}
                    className="flex items-start gap-3 text-xs text-slate-500"
                  >
                    <input
                      type="checkbox"
                      checked={agreedToTerms}
                      onChange={(e) => setAgreedToTerms(e.target.checked)}
                      className="mt-0.5 accent-blue-500"
                    />

                    <span>
                      I agree to the{" "}
                      <span className="text-blue-400 transition-colors duration-300 hover:text-blue-300">
                        Terms of Service
                      </span>{" "}
                      and{" "}
                      <span className="text-blue-400 transition-colors duration-300 hover:text-blue-300">
                        Privacy Policy
                      </span>
                      .
                    </span>
                  </motion.label>

                  <motion.button
                    variants={itemVariants}
                    whileHover={{
                      scale: 1.02,
                      boxShadow: "0px 8px 25px rgba(59, 130, 246, 0.25)",
                    }}
                    whileTap={{ scale: 0.97 }}
                    transition={{ duration: 0.2 }}
                    type="submit"
                    disabled={submitting}
                    className="w-full rounded-xl bg-blue-500 py-3.5 text-sm font-semibold text-white transition-colors duration-300 hover:bg-blue-400 disabled:cursor-not-allowed disabled:opacity-60"
                  >
                    {submitting ? "Creating Account..." : "Create Account"}
                  </motion.button>
                </form>

                <motion.div
                  variants={itemVariants}
                  className="my-6 flex items-center gap-4"
                >
                  <div className="h-px flex-1 bg-white/10" />
                  <span className="text-xs text-slate-600">OR</span>
                  <div className="h-px flex-1 bg-white/10" />
                </motion.div>

                <motion.button
                  variants={itemVariants}
                  whileHover={{
                    scale: 1.02,
                    backgroundColor: "rgba(255, 255, 255, 0.1)",
                    borderColor: "rgba(255, 255, 255, 0.2)",
                  }}
                  whileTap={{ scale: 0.97 }}
                  transition={{ duration: 0.2 }}
                  type="button"
                  className="flex w-full items-center justify-center gap-3 rounded-xl border border-white/10 bg-white/5 py-3 text-sm font-medium transition-colors duration-300"
                >
                  <span className="font-semibold text-blue-400">G</span>
                  Continue with Google
                </motion.button>

                <motion.p
                  variants={itemVariants}
                  className="mt-7 text-center text-sm text-slate-500"
                >
                  Already have an account?{" "}
                  <button
                    onClick={() => handleNavigate("/signin")}
                    className="font-medium text-blue-400 transition-colors duration-300 hover:text-blue-300"
                  >
                    Sign in
                  </button>
                </motion.p>
              </motion.div>

              <motion.div
                variants={itemVariants}
                whileHover={{ y: -2 }}
                className="mt-6 text-center"
              >
                <button
                  onClick={() => handleNavigate("/")}
                  className="text-sm text-slate-500 transition-colors duration-300 hover:text-blue-400"
                >
                  ← Back to home
                </button>
              </motion.div>
            </motion.div>
          </div>
        </main>
      )}
    </>
  );
}
