"use client";

import { useEffect, useRef, useState } from "react";
import { motion } from "framer-motion";
import { useRouter } from "next/navigation";
import Sidebar from "@/components/Sidebar";
import DashboardHeader from "@/components/dashboard/DashboardHeader";
import TripPlanningForm from "@/components/dashboard/TripPlanningForm";
import TripProposalCard from "@/components/dashboard/TripProposalCard";
import TripHistory from "@/components/dashboard/TripHistory";
import axios from "axios";

const starterPrompts = [
  {
    title: "Plan a trip",
    description: "Create a personalized travel itinerary.",
    prompt:
      "Help me plan a trip. Ask me for my destination, duration, budget, and interests.",
    icon: "✈️",
  },
  {
    title: "Find destinations",
    description: "Discover places based on your interests.",
    prompt: "Suggest travel destinations based on my interests and budget.",
    icon: "🌍",
  },
  {
    title: "Optimize my budget",
    description: "Plan a trip within your budget.",
    prompt: "Help me plan a memorable trip while staying within my budget.",
    icon: "💰",
  },
  {
    title: "Modify my itinerary",
    description: "Customize an existing travel plan.",
    prompt: "I want to modify my travel itinerary. Help me customize it.",
    icon: "🗺️",
  },
];
const categories = [
  { name: "Adventure", icon: "🏔️" },
  { name: "Culture", icon: "🏛️" },
  { name: "Food", icon: "🍜" },
  { name: "Relaxation", icon: "🏖️" },
  { name: "Nature", icon: "🌿" },
  { name: "Shopping", icon: "🛍️" },
];

const initialMessage = {
  id: 1,
  role: "assistant",
  type: "text",
  text: "Hi! 👋 I'm TravelAI, your personal travel planner. Use the trip form to add your starting location, destination, travel dates, budget, travelers, and interests. I can also answer travel questions and help refine a proposal.",
  time: "Just now",
};

function formatMoney(amount) {
  return new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 0,
  }).format(amount);
}

function formatDate(date) {
  if (!date) return "";

  return new Date(`${date}T00:00:00`).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

function getApiErrorMessage(error, fallback) {
  const detail = error?.response?.data?.detail || error?.response?.data?.message;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.msg || String(item)).join(", ");
  }
  return error?.message || fallback;
}

function getDuration(startDate, endDate, fallback = 3) {
  if (!startDate || !endDate) return fallback;

  const start = new Date(`${startDate}T00:00:00`);
  const end = new Date(`${endDate}T00:00:00`);

  return Math.max(
    1,
    Math.ceil((end.getTime() - start.getTime()) / 86400000) + 1,
  );
}

function makePlanFromApiResponse(response) {
  const trip = response.trip;
  const itinerary = response.itinerary;
  const costs = itinerary.cost_breakdown || {};

  return {
    id: trip.id,
    destination: trip.destination,
    dates: `${formatDate(trip.departure_date)} – ${formatDate(trip.return_date)}`,
    duration: itinerary.days.length,
    travelers: trip.travelers,
    budget: trip.total_budget,
    estimatedTotal: itinerary.estimated_total_cost,
    categories: (trip.travel_interests || []).map(
      (interest) => interest.charAt(0).toUpperCase() + interest.slice(1),
    ),
    status: "Awaiting approval",
    itinerary: itinerary.days.map((day) => ({
      day: day.day_number,
      title: day.title,
      icon: "🧭",
      description: day.activities
        .map((activity) =>
          [activity.name, activity.description].filter(Boolean).join(" — "),
        )
        .join(" "),
    })),
    costs: [
      { label: "Flights", amount: costs.flights, icon: "✈️" },
      { label: "Accommodation", amount: costs.accommodation, icon: "🏨" },
      { label: "Food", amount: costs.food, icon: "🍽️" },
      { label: "Transportation", amount: costs.transportation, icon: "🚆" },
      { label: "Activities", amount: costs.activities, icon: "🎟️" },
    ],
  };
}

function getCategories(text) {
  const lower = text.toLowerCase();

  const mapping = [
    ["Adventure", ["adventure", "hiking", "trekking", "outdoor"]],
    ["Culture", ["culture", "historical", "history", "heritage"]],
    ["Food", ["food", "culinary", "restaurant", "cuisine"]],
    ["Relaxation", ["relax", "relaxation", "beach", "spa"]],
    ["Nature", ["nature", "wildlife", "forest", "waterfall"]],
    ["Shopping", ["shopping", "markets", "souvenirs"]],
  ];

  return mapping
    .filter(([, keywords]) =>
      keywords.some((keyword) => lower.includes(keyword)),
    )
    .map(([category]) => category);
}

function extractBudget(text) {
  const match = text.match(
    /(?:₹|rs\.?\s*|inr\s*)\s*([\d,]+)|(?:budget|spend|cost|under|within|around|approximately|approx\.?)\s*(?:of\s*)?(?:₹|rs\.?\s*|inr\s*)?([\d,]+)/i,
  );

  const value = match?.[1] || match?.[2];

  if (!value) return null;

  const amount = Number(value.replace(/,/g, ""));

  return Number.isFinite(amount) && amount > 0 ? amount : null;
}

function extractDuration(text) {
  const match = text.match(/(\d+)\s*(?:-\s*)?(?:days?|nights?)/i);

  return match ? Math.max(1, Math.min(30, Number(match[1]))) : null;
}

function extractTravelers(text) {
  const match = text.match(
    /(\d+)\s*(?:people|persons|travelers|travellers|adults|members|guests)/i,
  );

  if (match) {
    return Math.max(1, Math.min(20, Number(match[1])));
  }

  if (/\b(?:solo|just me|alone|myself)\b/i.test(text)) return 1;
  if (/\bcouple\b/i.test(text)) return 2;

  return null;
}

function extractDestination(text) {
  const patterns = [
    /\b(?:to|in|visit|visiting|explore|exploring|destination is|destination:)\s+([a-z][a-z\s,.'-]{1,45}?)(?=\s+(?:for|with|under|within|on|from|between|and|budget|for\s+\d)|[,.;!?]|$)/i,
    /\b(?:trip|travel|vacation|holiday)\s+(?:to|in)\s+([a-z][a-z\s,.'-]{1,45}?)(?=\s+(?:for|with|under|within|on|from|between|and|budget)|[,.;!?]|$)/i,
  ];

  for (const pattern of patterns) {
    const match = text.match(pattern);

    if (match?.[1]) {
      const value = match[1].trim().replace(/[.,!?]+$/, "");

      if (
        value.length >= 2 &&
        !/^(a|the|my|some|an|this|next|there|here)$/i.test(value)
      ) {
        return value
          .split(/\s+/)
          .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
          .join(" ");
      }
    }
  }

  return null;
}

function extractDates(text) {
  const match = text.match(
    /\b(\d{4}-\d{2}-\d{2})\s*(?:to|through|until|-)\s*(\d{4}-\d{2}-\d{2})\b/i,
  );

  if (!match) return null;

  return {
    startDate: match[1],
    endDate: match[2],
  };
}

function updateDetailsFromMessage(text, previous) {
  const lower = text.toLowerCase();
  const updated = { ...previous };

  const destination = extractDestination(text);
  const budget = extractBudget(text);
  const duration = extractDuration(text);
  const travelers = extractTravelers(text);
  const categoriesFound = getCategories(text);
  const dates = extractDates(text);

  if (destination) updated.destination = destination;
  if (budget) updated.budget = budget;
  if (duration) updated.duration = duration;
  if (travelers) updated.travelers = travelers;

  if (dates) {
    updated.startDate = dates.startDate;
    updated.endDate = dates.endDate;
    updated.duration = getDuration(dates.startDate, dates.endDate);
  }

  const isCategoryModification =
    /\b(add|include|focus on|more|prefer|interested in|change.*(?:activity|interest|style)|switch to)\b/i.test(
      text,
    );

  if (categoriesFound.length > 0) {
    if (isCategoryModification) {
      updated.categories = [
        ...new Set([...updated.categories, ...categoriesFound]),
      ];
    } else if (!updated.destination || !previous.destination) {
      updated.categories = categoriesFound;
    } else {
      updated.categories = [
        ...new Set([...updated.categories, ...categoriesFound]),
      ];
    }
  }

  const removeMatch = lower.match(
    /\b(?:remove|exclude|without|no more)\s+(adventure|culture|food|relaxation|nature|shopping)\b/i,
  );

  if (removeMatch) {
    const category = categories.find(
      (item) => item.name.toLowerCase() === removeMatch[1].toLowerCase(),
    );

    if (category) {
      updated.categories = updated.categories.filter(
        (item) => item !== category.name,
      );
    }
  }

  const durationOnly =
    duration !== null &&
    !destination &&
    !budget &&
    !travelers &&
    categoriesFound.length === 0;

  if (durationOnly && updated.startDate && updated.endDate) {
    const start = new Date(`${updated.startDate}T00:00:00`);
    const end = new Date(start);
    end.setDate(start.getDate() + duration - 1);

    updated.endDate = [
      end.getFullYear(),
      String(end.getMonth() + 1).padStart(2, "0"),
      String(end.getDate()).padStart(2, "0"),
    ].join("-");

    updated.duration = duration;
  }

  if (/\b(?:solo|just me|alone)\b/i.test(text)) {
    updated.travelers = 1;
  }

  return updated;
}

function getMissingDetails(details) {
  const missing = [];

  if (!details.origin) missing.push("starting location");
  if (!details.destination) missing.push("destination");
  if (!details.budget || details.budget <= 0) missing.push("budget");
  if (!details.startDate || !details.endDate)
    missing.push("departure and return dates");
  if (!details.travelers || details.travelers < 1)
    missing.push("number of travelers");
  if (!details.categories.length) missing.push("travel interests");

  return missing;
}

function formatMissingDetails(missing) {
  if (missing.length === 1) {
    return `I still need your ${missing[0]}. Could you share it with me?`;
  }

  return `I'm almost ready to create your proposal! Please tell me your ${missing.join(
    ", ",
  )}. You can share everything in one message.`;
}

export default function DashboardPage() {
  const router = useRouter();
  const [messages, setMessages] = useState([initialMessage]);
  const [input, setInput] = useState("");
  const [isTyping, setIsTyping] = useState(false);

  const [details, setDetails] = useState({
    origin: "",
    destination: "",
    startDate: "",
    endDate: "",
    duration: null,
    budget: null,
    travelers: null,
    categories: [],
  });

  const [activePlan, setActivePlan] = useState(null);
  const [trips, setTrips] = useState([]);
  const [notice, setNotice] = useState("");
  const [planningForm, setPlanningForm] = useState({
    departureLocation: "",
    destination: "",
    startDate: "",
    endDate: "",
    budget: "",
    travelers: "1",
    guestNationality: "",
    categories: ["Nature"],
  });
  const [planningFormError, setPlanningFormError] = useState("");

  const messagesEndRef = useRef(null);
  const timerRef = useRef(null);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({
      behavior: "smooth",
      block: "end",
    });
  }, [messages, isTyping]);

  useEffect(() => {
    const destination = new URLSearchParams(window.location.search).get(
      "destination",
    );
    if (!destination) return;

    const timeoutId = window.setTimeout(
      () =>
        setPlanningForm((current) => ({ ...current, destination })),
      0,
    );
    return () => window.clearTimeout(timeoutId);
  }, []);

  useEffect(() => {
    return () => {
      if (timerRef.current) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const appendAssistantMessage = (text, extra = {}) => {
    setMessages((current) => [
      ...current,
      {
        id: Date.now() + Math.random(),
        role: "assistant",
        type: "text",
        text,
        time: "Just now",
        ...extra,
      },
    ]);
  };

  const requestTripPlan = async (tripDetails) => {
    const apiUrl = process.env.NEXT_PUBLIC_API_URL;
    const token = localStorage.getItem("access_token");
    if (!apiUrl) throw new Error("API URL is not configured.");
    if (!token) {
      router.replace("/signin");
      throw new Error("Please sign in to generate a trip plan.");
    }

    try {
      // POST /trip/custom-trip-plan: generate and save a personalized itinerary.
      const { data } = await axios.post(
        `${apiUrl}/trip/custom-trip-plan`,
        {
          origin: tripDetails.origin,
          destination: tripDetails.destination,
          departure_date: tripDetails.startDate,
          return_date: tripDetails.endDate,
          total_budget: Number(tripDetails.budget),
          travelers: Number(tripDetails.travelers),
          travel_interests: tripDetails.categories.map((item) =>
            item.toLowerCase(),
          ),
        },
        { headers: { Authorization: `Bearer ${token}` } },
      );
      return makePlanFromApiResponse(data);
    } catch (error) {
      if ([401, 403].includes(error.response?.status)) {
        localStorage.removeItem("access_token");
        router.replace("/signin");
      }
      throw error;
    }
  };

  const processUserMessage = async (text) => {
    // Handle final approval requests.
    if (
      activePlan &&
      activePlan.status === "Awaiting approval" &&
      /\b(approve this plan|i approve|approve|approved|confirm|confirmed|proceed|go ahead|book it|finalize)\b/i.test(
        text,
      )
    ) {
      const apiUrl = process.env.NEXT_PUBLIC_API_URL;
      const token = localStorage.getItem("access_token");
      if (!apiUrl || !token) {
        appendAssistantMessage(
          "Your session or API configuration is missing. Please sign in again before confirming this trip.",
        );
        if (!token) router.replace("/signin");
        return;
      }

      try {
        // PUT /trip/history/{trip_id}: save the user's approval status for this trip.
        await axios.put(
          `${apiUrl}/trip/history/${activePlan.id}`,
          { status: "booking_requested" },
          { headers: { Authorization: `Bearer ${token}` } },
        );
      } catch (error) {
        if ([401, 403].includes(error.response?.status)) {
          localStorage.removeItem("access_token");
          router.replace("/signin");
        }
        appendAssistantMessage(
          getApiErrorMessage(
            error,
            "Unable to update this trip in your history.",
          ),
        );
        return;
      }

      const approvedPlan = { ...activePlan, status: "Booking requested" };
      setActivePlan(approvedPlan);
      setTrips((current) =>
        current.map((trip) =>
          trip.id === approvedPlan.id ? approvedPlan : trip,
        ),
      );
      setMessages((current) =>
        current.map((message) =>
          message.type === "plan" && message.plan.id === approvedPlan.id
            ? { ...message, plan: approvedPlan }
            : message,
        ),
      );
      appendAssistantMessage(
        `Your proposal for ${approvedPlan.destination} has been approved and saved to your trip history. The estimated budget is ${formatMoney(approvedPlan.estimatedTotal)}. Please note that this does not make a reservation.`,
      );
      setNotice("Trip approval saved to your account.");
      return;
    }

    // Handle requests to modify an existing proposal.
    const modificationIntent =
      /\b(change|modify|update|adjust|reduce|increase|add|remove|include|exclude|make it|instead|cheaper|more expensive|extend|shorten|different|switch|replace)\b/i.test(
        text,
      );

    if (
      activePlan &&
      activePlan.status === "Awaiting approval" &&
      modificationIntent
    ) {
      const updatedDetails = updateDetailsFromMessage(text, details);
      const missing = getMissingDetails(updatedDetails);

      if (missing.length > 0) {
        setDetails(updatedDetails);

        appendAssistantMessage(
          `I can update your proposal. ${formatMissingDetails(missing)}`,
        );

        return;
      }

      setDetails(updatedDetails);

      let revisedPlan;
      try {
        revisedPlan = await requestTripPlan(updatedDetails);
      } catch (error) {
        appendAssistantMessage(
          getApiErrorMessage(error, "Unable to update the trip proposal."),
        );
        return;
      }

      setActivePlan(revisedPlan);
      setTrips((current) => [revisedPlan, ...current]);

      setMessages((current) => [
        ...current,
        {
          id: Date.now() + Math.random(),
          role: "assistant",
          type: "plan",
          plan: revisedPlan,
          text: "I've revised your proposal based on your feedback. Please review the updated itinerary and estimated expenses below.",
          time: "Just now",
        },
        {
          id: Date.now() + Math.random(),
          role: "assistant",
          type: "text",
          text: "Are you happy with this updated plan? You can request more changes, or approve it when you're ready.",
          time: "Just now",
        },
      ]);

      setNotice("Your trip proposal has been updated.");
      return;
    }

    // If the user requests changes to an already-approved trip,
    // start a new proposal rather than silently changing history.
    if (
      activePlan &&
      activePlan.status === "Booking requested" &&
      modificationIntent
    ) {
      const updatedDetails = updateDetailsFromMessage(text, details);
      const missing = getMissingDetails(updatedDetails);

      if (missing.length > 0) {
        setDetails(updatedDetails);

        appendAssistantMessage(
          `Let's create a revised proposal. ${formatMissingDetails(missing)}`,
        );

        return;
      }

      setDetails(updatedDetails);

      let revisedPlan;
      try {
        revisedPlan = await requestTripPlan(updatedDetails);
      } catch (error) {
        appendAssistantMessage(
          getApiErrorMessage(
            error,
            "Unable to create the revised trip proposal.",
          ),
        );
        return;
      }

      setActivePlan(revisedPlan);
      setTrips((current) => [revisedPlan, ...current]);

      setMessages((current) => [
        ...current,
        {
          id: Date.now() + Math.random(),
          role: "assistant",
          type: "plan",
          plan: revisedPlan,
          text: "I've created a new proposal based on your requested changes. Your previously approved trip remains in your history.",
          time: "Just now",
        },
        {
          id: Date.now() + Math.random(),
          role: "assistant",
          type: "text",
          text: "Please review this new proposal. Would you like any further modifications, or are you ready to approve it?",
          time: "Just now",
        },
      ]);

      return;
    }

    // Let the user explicitly ask the assistant to prompt for final approval.
    if (
      activePlan &&
      activePlan.status === "Awaiting approval" &&
      /\b(ask me for final approval|please ask for final approval|request final approval|ready for final approval)\b/i.test(
        text,
      )
    ) {
      appendAssistantMessage(
        `Your proposal for ${activePlan.destination} is ready for final review. If you are satisfied with the itinerary and estimated cost of ${formatMoney(activePlan.estimatedTotal)}, type "Approve this plan" to confirm. You can still request changes before approving.`,
      );
      return;
    }

    // Positive feedback is not approval; ask for an explicit confirmation.
    if (
      activePlan &&
      activePlan.status === "Awaiting approval" &&
      /\b(looks good|happy with (?:this|the) plan|i like (?:this|the) plan|this plan is good)\b/i.test(
        text,
      )
    ) {
      appendAssistantMessage(
        `I'm glad you like the proposal! Before I mark it approved, please type "Approve this plan" to give your explicit final approval. If you'd like any changes, just tell me what to update.`,
      );
      return;
    }

    // Collect initial requirements or update incomplete requirements.
    try {
      const reply = await requestTravelAssistant([
        ...messages.filter((message) => message.type === "text").slice(-11),
        { role: "user", text },
      ]);
      appendAssistantMessage(reply);
    } catch (error) {
      if (error.message === "Please sign in to chat with TravelAI.") {
        router.replace("/signin");
      }
      appendAssistantMessage(error.message || "TravelAI is unavailable.");
    }
  };

  const requestTravelAssistant = (conversation) =>
    new Promise((resolve, reject) => {
      const apiUrl = process.env.NEXT_PUBLIC_API_URL;
      const token = localStorage.getItem("access_token");
      if (!apiUrl) {
        reject(new Error("API URL is not configured."));
        return;
      }
      if (!token) {
        reject(new Error("Please sign in to chat with TravelAI."));
        return;
      }

      const socketUrl = `${apiUrl.replace(/^http/, "ws").replace(/\/+$/, "")}/agent/chat?token=${encodeURIComponent(token)}`;
      // WS /agent/chat: send the conversation to the authenticated travel assistant.
      const socket = new WebSocket(socketUrl);
      let settled = false;
      const rejectOnce = (error) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timeoutId);
        reject(error);
      };
      const resolveOnce = (reply) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timeoutId);
        resolve(reply);
      };
      const timeoutId = window.setTimeout(() => {
        socket.close();
        rejectOnce(new Error("TravelAI did not respond in time. Please try again."));
      }, 90000);

      socket.onopen = () => {
        socket.send(
          JSON.stringify({
            messages: conversation.map((message) => ({
              role: message.role,
              content: message.text,
            })),
          }),
        );
      };
      socket.onmessage = (event) => {
        window.clearTimeout(timeoutId);
        try {
          const response = JSON.parse(event.data);
          if (response.error) {
            rejectOnce(new Error(response.error));
          } else if (typeof response.message === "string") {
            resolveOnce(response.message);
          } else {
            rejectOnce(new Error("TravelAI returned an invalid response."));
          }
        } catch (error) {
          rejectOnce(
            error instanceof SyntaxError
              ? new Error("TravelAI returned an invalid response.")
              : error,
          );
        } finally {
          socket.close();
        }
      };
      socket.onerror = () => {
        rejectOnce(new Error("Unable to connect to TravelAI."));
      };
      socket.onclose = (event) => {
        if (!settled) {
          rejectOnce(
            event.code === 4401
              ? new Error("Please sign in to chat with TravelAI.")
              : new Error("TravelAI closed the connection before replying."),
          );
        }
      };
    });

  const sendMessage = async (value = input) => {
    const text = value.trim();

    if (!text || isTyping) return;

    setInput("");
    setNotice("");

    setMessages((current) => [
      ...current,
      {
        id: Date.now() + Math.random(),
        role: "user",
        type: "text",
        text,
        time: "Just now",
      },
    ]);

    setIsTyping(true);

    if (activePlan) {
      timerRef.current = window.setTimeout(() => {
        processUserMessage(text)
          .catch((error) =>
            appendAssistantMessage(
              error.message || "Unable to process your trip request.",
            ),
          )
          .finally(() => {
            setIsTyping(false);
            timerRef.current = null;
          });
      }, 400);
      return;
    }

    const conversation = [
      ...messages.filter((message) => message.type === "text").slice(-11),
      { role: "user", text },
    ];
    try {
      const reply = await requestTravelAssistant(conversation);
      appendAssistantMessage(reply);
    } catch (error) {
      if (error.message === "Please sign in to chat with TravelAI.") {
        router.replace("/signin");
      }
      appendAssistantMessage(error.message || "TravelAI is unavailable.");
    } finally {
      setIsTyping(false);
    }
  };

  const handlePlanningFormSubmit = async (event) => {
    event.preventDefault();
    setPlanningFormError("");

    const origin = planningForm.origin.trim();
    const destination = planningForm.destination.trim();
    const departureLocation = planningForm.departureLocation.trim();
    const budget = Number(planningForm.budget);
    const startDate = planningForm.startDate;
    const endDate = planningForm.endDate;
    const travelers = Number(planningForm.travelers);

    if (
      !departureLocation ||
      !destination ||
      !startDate ||
      !endDate ||
      !Number.isFinite(budget) ||
      budget < 10000
    ) {
      setPlanningFormError(
        "Please complete your departure location, destination, dates, and a valid budget.",
      );
      return;
    }

    if (endDate <= startDate) {
      setPlanningFormError(
        "The return date must be after the departure date.",
      );
      return;
    }

    const tripDays =
      (new Date(`${endDate}T00:00:00`).getTime() -
        new Date(`${startDate}T00:00:00`).getTime()) /
        86400000 +
      1;
    if (tripDays > 31) {
      setPlanningFormError("Trip duration cannot exceed 31 days.");
      return;
    }

    if (!planningForm.categories.length) {
      setPlanningFormError("Choose at least one travel interest.");
      return;
    }

    const formattedBudget = budget.toLocaleString("en-IN");

    const requestText = `Plan a trip from ${departureLocation} to ${destination}, ${startDate} to ${endDate}, for ${travelers} traveler(s), within ₹${formattedBudget} INR.`;
    setMessages((current) => [...current, {
      id: Date.now(), role: "user", type: "text", text: requestText, time: "Just now",
    }]);
    setIsTyping(true);
    try {
      const token = localStorage.getItem("access_token");
      const response = await axios.post(
        `${process.env.NEXT_PUBLIC_API_URL}/trip/custom-trip-plan`,
        {
          origin: departureLocation,
          destination,
          departure_date: startDate,
          return_date: endDate,
          total_budget: budget,
          travelers,
          guest_nationality: planningForm.guestNationality.trim().toUpperCase() || null,
          travel_interests: planningForm.categories.map((category) => category.toLowerCase()),
        },
        { headers: token ? { Authorization: `Bearer ${token}` } : {} },
      );
      const itinerary = response.data.itinerary;
      const flights = itinerary.flight_information;
      const flightText = flights.flight_options?.length
        ? flights.flight_options.map((flight) => typeof flight === "string" ? flight : JSON.stringify(flight)).join("\n")
        : "No flight options were returned.";
      const daysText = itinerary.days.map((day) =>
        `Day ${day.day_number} · ${day.date} · ${day.title}\n${day.activities.map((activity) => `• ${activity.time} ${activity.name}: ${activity.description} (₹${activity.estimated_cost})`).join("\n")}`,
      ).join("\n\n");
      appendAssistantMessage(
        `${itinerary.summary}\n\nFlights (${flights.search_status}):\n${flightText}\n\nEstimated total: ₹${itinerary.estimated_total_cost} / ₹${itinerary.total_budget} INR\n\n${daysText}\n\nTips:\n${itinerary.practical_tips.map((tip) => `• ${tip}`).join("\n")}`,
      );
    } catch (error) {
      const detail = error.response?.data?.detail;
      const structuredMessage = detail?.error?.message;
      const structuredSummary = detail?.error?.summary;
      setPlanningFormError(
        typeof detail === "string"
          ? detail
          : [structuredMessage, structuredSummary].filter(Boolean).join(" ")
            || "Trip planning failed. Check the server logs and try again."
      );
    } finally {
      setIsTyping(false);
    }
  };

  const togglePlanningCategory = (category) => {
    setPlanningForm((current) => ({
      ...current,
      categories: current.categories.includes(category)
        ? current.categories.filter((item) => item !== category)
        : [...current.categories, category],
    }));
    setPlanningFormError("");
  };

  const resetChat = () => {
    if (timerRef.current) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }

    setMessages([
      {
        ...initialMessage,
        id: Date.now(),
      },
    ]);

    setInput("");
    setIsTyping(false);
    setDetails({
      origin: "",
      destination: "",
      startDate: "",
      endDate: "",
      duration: null,
      budget: null,
      travelers: null,
      categories: [],
    });
    setActivePlan(null);
    setNotice("");
    setPlanningForm({
      departureLocation: "",
      destination: "",
      startDate: "",
      endDate: "",
      budget: "",
      travelers: "1",
      guestNationality: "",
      categories: ["Nature"],
    });
    setPlanningFormError("");
  };

  return (
    <main className="min-h-screen bg-slate-950 text-white">
      <Sidebar />

      <div className="min-h-screen lg:pl-64">
        <DashboardHeader />

        <div className="relative mx-auto max-w-[1600px] px-4 py-6 sm:px-8 lg:px-10 lg:py-8">
          <motion.div
            aria-hidden="true"
            initial={{ opacity: 0, scale: 0.85 }}
            animate={{ opacity: 1, scale: 1 }}
            transition={{ duration: 0.8, ease: "easeOut" }}
            className="pointer-events-none absolute right-0 top-0 h-80 w-80 rounded-full bg-blue-500/[0.07] blur-[120px]"
          />

          <motion.div
            initial={{ opacity: 0, y: 14 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.45, ease: "easeOut" }}
            className="relative mb-7 flex flex-wrap items-end justify-between gap-4"
          >
            <div>
              <p className="text-xs font-semibold uppercase tracking-[0.2em] text-blue-400">
                Your AI travel companion
              </p>

              <h1 className="mt-2 text-3xl font-bold tracking-tight sm:text-4xl">
                Let&apos;s plan your next adventure
              </h1>

              <p className="mt-3 max-w-2xl text-sm leading-6 text-slate-400">
                Describe your ideal trip, refine your itinerary through
                conversation, and approve your proposal when you&apos;re satisfied.
              </p>
            </div>

            <motion.button
              type="button"
              whileHover={{ y: -1 }}
              whileTap={{ scale: 0.97 }}
              onClick={resetChat}
              className="rounded-xl border border-white/10 px-4 py-2.5 text-sm text-slate-300 transition hover:border-blue-400/30 hover:text-white"
            >
              + New conversation
            </motion.button>
          </motion.div>

          <div className="mb-6 grid gap-4 sm:grid-cols-3">
            {[
              {
                label: "Approved trips",
                value: trips.length,
                icon: "🧳",
              },
              {
                label: "Current destination",
                value: activePlan?.destination || "Not selected",
                icon: "🌍",
              },
              {
                label: "Estimated budget",
                value: activePlan
                  ? formatMoney(activePlan.estimatedTotal)
                  : "Not generated",
                icon: "💰",
              },
            ].map((item, index) => (
              <motion.div
                key={item.label}
                initial={{ opacity: 0, y: 10 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: index * 0.08 }}
                className="rounded-2xl border border-white/[0.07] bg-slate-900/70 p-5"
              >
                <div className="flex items-center justify-between">
                  <p className="text-xs text-slate-400">{item.label}</p>
                  <span className="text-xl">{item.icon}</span>
                </div>

                <p className="mt-4 truncate text-xl font-bold">{item.value}</p>
              </motion.div>
            ))}
          </div>

          <motion.section
            initial={{ opacity: 0, y: 18 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.5, delay: 0.12, ease: "easeOut" }}
            className="overflow-hidden rounded-3xl border border-white/8 bg-slate-900/70 shadow-2xl shadow-black/10"
          >
            <div className="flex items-center justify-between border-b border-white/[0.07] px-5 py-4 sm:px-6">
              <div className="flex items-center gap-3">
                <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-linear-to-br from-blue-500 to-indigo-600 text-xl shadow-lg shadow-blue-500/20">
                  ✦
                </div>

                <div>
                  <h2 className="text-sm font-semibold">TravelAI Assistant</h2>

                  <p className="mt-1 text-xs text-slate-500">
                    Plan · Modify · Review · Approve
                  </p>
                </div>
              </div>

              <span className="flex items-center gap-2 rounded-full border border-emerald-400/20 bg-emerald-500/[0.07] px-3 py-2 text-xs text-emerald-300">
                <span className="h-2 w-2 rounded-full bg-emerald-400" />
                Online
              </span>
            </div>

            <div className="max-h-[75vh] min-h-112.5 space-y-6 overflow-y-auto px-4 py-6 sm:px-6">
              {messages.map((message) => (
                <motion.div
                  key={message.id}
                  initial={{ opacity: 0, y: 10, scale: 0.99 }}
                  animate={{ opacity: 1, y: 0, scale: 1 }}
                  transition={{ duration: 0.25, ease: "easeOut" }}
                  className={`flex gap-3 ${
                    message.role === "user" ? "flex-row-reverse" : ""
                  }`}
                >
                  <div
                    className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-sm ${
                      message.role === "assistant"
                        ? "bg-blue-500/15 text-blue-300"
                        : "bg-slate-700 text-white"
                    }`}
                  >
                    {message.role === "assistant" ? "✦" : "JD"}
                  </div>

                  <div
                    className={`min-w-0 max-w-[95%] sm:max-w-[85%] ${
                      message.role === "user" ? "text-right" : ""
                    }`}
                  >
                    {message.type === "text" ? (
                      <div
                        className={`inline-block rounded-2xl px-4 py-3 text-left text-sm leading-7 ${
                          message.role === "assistant"
                            ? "rounded-tl-md border border-white/6 bg-slate-800 text-slate-200"
                            : "rounded-tr-md bg-blue-500 text-white"
                        }`}
                      >
                        {message.text}
                      </div>
                    ) : (
                      <TripProposalCard
                        plan={message.plan}
                        formatMoney={formatMoney}
                        onRequestApproval={() =>
                          sendMessage("Please ask me for final approval.")
                        }
                      />
                    )}

                    <p className="mt-1.5 px-1 text-[10px] text-slate-600">
                      {message.time}
                    </p>
                  </div>
                </motion.div>
              ))}

              {!activePlan && (
                <TripPlanningForm
                  form={planningForm}
                  setForm={setPlanningForm}
                  error={planningFormError}
                  onSubmit={handlePlanningFormSubmit}
                  isTyping={isTyping}
                  categories={categories}
                  onToggleCategory={togglePlanningCategory}
                />
              )}

              {isTyping && (
                <div className="flex items-center gap-3">
                  <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-blue-500/15 text-blue-300">
                    ✦
                  </div>

                  <div className="flex gap-1 rounded-2xl rounded-tl-md border border-white/6 bg-slate-800 px-4 py-4">
                    <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-blue-400" />
                    <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-blue-400 [animation-delay:150ms]" />
                    <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-blue-400 [animation-delay:300ms]" />
                  </div>
                </div>
              )}

              <div ref={messagesEndRef} />
            </div>

            {messages.length === 1 && (
              <div className="border-t border-white/6 px-4 pb-5 sm:px-6">
                <p className="mb-3 text-xs font-medium text-slate-500">
                  START WITH AN IDEA
                </p>

                <div className="grid gap-2 sm:grid-cols-2">
                  {starterPrompts.map((item, index) => (
                    <motion.button
                      key={item.title}
                      type="button"
                      initial={{ opacity: 0, y: 8 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ duration: 0.25, delay: index * 0.06 }}
                      whileHover={{ y: -2 }}
                      whileTap={{ scale: 0.98 }}
                      onClick={() => {
                        setInput(item.prompt);
                        document.getElementById("travel-chat-input")?.focus();
                      }}
                      className="flex items-center gap-3 rounded-xl border border-white/[0.07] bg-slate-950/40 p-3 text-left text-xs text-slate-300 transition hover:border-blue-400/30 hover:bg-blue-500/6"
                    >
                      <span className="text-lg">{item.icon}</span>
                      <span>{item.title}</span>
                      <span className="ml-auto text-slate-600">↗</span>
                    </motion.button>
                  ))}
                </div>
              </div>
            )}

            <motion.form
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.3, delay: 0.18 }}
              onSubmit={(event) => {
                event.preventDefault();
                sendMessage();
              }}
              className="border-t border-white/[0.07] bg-slate-950/50 p-4 sm:p-5"
            >
              {notice && (
                <div className="mb-3 rounded-xl border border-blue-400/15 bg-blue-500/6 px-4 py-3 text-xs text-blue-300">
                  {notice}
                </div>
              )}

              <div className="flex items-end gap-3 rounded-2xl border border-white/10 bg-slate-900 p-2 focus-within:border-blue-400/40">
                <textarea
                  id="travel-chat-input"
                  value={input}
                  onChange={(event) => setInput(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey) {
                      event.preventDefault();
                      sendMessage();
                    }
                  }}
                  rows={1}
                  placeholder="Tell TravelAI what you want or request a change..."
                  className="max-h-40 min-h-12 flex-1 resize-y bg-transparent px-3 py-3 text-sm text-white outline-none placeholder:text-slate-600"
                />

                <button
                  type="submit"
                  disabled={!input.trim() || isTyping}
                  className="mb-1 flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-blue-500 text-lg transition hover:bg-blue-400 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  ↑
                </button>
              </div>

              <p className="mt-2 text-center text-[10px] text-slate-600">
                TravelAI · Review and approve the proposal before any booking
                workflow.
              </p>
            </motion.form>
          </motion.section>

          <TripHistory trips={trips} formatMoney={formatMoney} />

          <footer className="mt-12 border-t border-white/[0.07] py-6 text-center text-xs text-slate-600">
            © {new Date().getFullYear()} TravelAI · Your journey, thoughtfully
            planned.
          </footer>
        </div>
      </div>
    </main>
  );
}
