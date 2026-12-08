// controllers/chatbotController.js
import axios from "axios";

export const chatbotQuery = async (req, res) => {
  try {
    const query = typeof req.body?.query === "string" ? req.body.query.trim() : "";

    if (!query) {
      return res.status(400).json({ message: "Query is required" });
    }

    const pythonRes = await axios.post("http://127.0.0.1:9000/query", {
      user_id: req.user.id,
      query,
      top_k: 3,
    }, { timeout: 45_000 });

    const { answer, sources } = pythonRes.data;

    res.json({
      message: "Chatbot response ✅",
      response: answer,
      sources: sources,
    });
  } catch (error) {
    console.error("Chatbot request failed:", error.response?.status || error.code);
    res.status(502).json({
      message: "The chatbot is temporarily unavailable. Please try again.",
    });
  }
};
